"""Conservative source markers for reconciliation, never authority to book or pair."""
import hashlib
import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Meaning:
    flow: str
    reason: str
    reference: str = ""
    related: str = ""
    principal_cents: int = 0
    interest_cents: int = 0
    merchant: str = ""


_EXACT = {
    "BANK FEE": "fee",
    "SERVICE FEE": "fee",
    "MONTHLY FEE": "fee",
    "MONTHLY ACCOUNT FEE": "fee",
    "INTEREST EARNED": "interest",
    "EARNED INTEREST": "interest",
    "INTEREST CHARGE": "interest_charge",
    "INTEREST CHARGED": "interest_charge",
    "REFUND": "refund",
    "REIMBURSEMENT": "reimbursement",
    "REVERSAL": "reversal",
    "TRANSFER": "internal_transfer",
    "INTERNAL TRANSFER": "internal_transfer",
    "CARD PAYMENT": "card_payment",
    "CREDIT CARD PAYMENT": "card_payment",
    "INVESTMENT TRANSFER": "investment_transfer",
    "LOAN DRAW": "debt_draw",
    "DEBT DRAW": "debt_draw",
    "ATM WITHDRAWAL": "withdrawal",
}
_PREFIX = {
    "CARD PURCHASE": "purchase",
    "DEBIT CARD PURCHASE": "purchase",
    "POS PURCHASE": "purchase",
    "CARD SALE": "purchase",
    "PAYROLL DEPOSIT": "income",
    "LOAN PAYMENT": "debt_payment",
}
_BREAKDOWN = re.compile(r"PRINCIPAL ([0-9]{1,17}\.[0-9]{2}) INTEREST ([0-9]{1,17}\.[0-9]{2})")
_NATIVE = {
    "plaid:purchase": "purchase",
    "plaid:refund": "refund",
    "plaid:bank charge": "fee",
    "ofx:pos": "purchase",
    "ofx:fee": "fee",
    "ofx:srvchg": "fee",
}
# These codes constrain a marker but do not establish a flow on their own.
_COMPATIBLE = {
    "ofx:atm": {"withdrawal"},
    "ofx:directdep": {"income"},
    "ofx:int": {"interest", "interest_charge"},
    "plaid:interest": {"interest", "interest_charge"},
    "ofx:xfer": {"internal_transfer", "investment_transfer"},
    "plaid:transfer": {"internal_transfer", "investment_transfer"},
}
_OUT = {"purchase", "fee", "withdrawal", "interest_charge", "debt_payment"}
_OFFSETS = {"refund", "reimbursement", "reversal"}
_IN = {"income", "interest", "debt_draw"} | _OFFSETS
_TRANSFERS = {"internal_transfer", "card_payment", "investment_transfer"}

# A second operation or status in the name slot defeats the whole marker.
_RESERVED = frozenset("""
    ADJUSTMENT ATM AUTH AUTHORISATION AUTHORISED AUTHORIZATION AUTHORIZED AUTOPAY
    BALANCE BILL CANCEL CANCELED CANCELLED CARD CASH CASHBACK CHARGEBACK COUNTERPART
    CREDIT DEBIT DEBT DECLINED DEPOSIT DISPUTED DRAW ESTIMATE ESTIMATED ETRANSFER
    EXPECTED FAILED FEE HOLD INTEREST LOAN MEMO NOT PAYMENT PAYROLL PENDING POS
    PREAUTH PREAUTHORIZATION PREAUTHORIZED PRINCIPAL PURCHASE REF REFERENCE REFUND
    REFUNDED REIMBURSED REIMBURSEMENT REJECTED REMINDER RETURN RETURNED REVERSAL
    REVERSED SALE SCHEDULED TRANSFER UNPOSTED VOID VOIDED WITHDRAWAL
""".split())


def reference_hash(value: str) -> str:
    """Compare explicit IDs without discarding separators or leading zeros."""
    if not isinstance(value, str) or not value.isascii():
        return ""
    token = value.strip(" ").upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,62}[A-Z0-9]", token):
        return ""
    compact = token.replace("-", "").replace("_", "")
    if compact in {"NONE", "NULL", "UNKNOWN", "PENDING", "NOTPROVIDED", "NOTAVAILABLE"}:
        return ""
    if not compact.strip("0X"):
        return ""
    return hashlib.sha256(b"posting-reference:v1:" + token.encode("ascii")).hexdigest()


def _references(text: str) -> tuple[str, dict[str, str]] | None:
    """Only standalone, unique suffix fields carry relationship evidence."""
    fields = {}
    while ":" in text:
        text, _, field = text.rpartition(" ")
        tag, _, value = field.partition(":")
        if tag not in {"REF", "ORIGINAL", "COUNTERPART"} or tag in fields:
            return None
        digest = reference_hash(value)
        if not digest:
            return None
        fields[tag] = digest
    return text, fields


def _marker(text: str) -> tuple[str, str]:
    if text in _EXACT:
        return _EXACT[text], ""
    for marker, flow in _PREFIX.items():
        if text == marker or text.startswith(marker + " "):
            return flow, text[len(marker):].strip()
    return "", text


def classify(description: str, amount_cents: int, *, code: str = "") -> Meaning:
    """Use only a whole source marker or an unambiguous native transaction code."""
    if type(amount_cents) is not int or not 0 < abs(amount_cents) < 2**63:
        return Meaning("unknown", "invalid_amount")
    if not isinstance(description, str) or not re.fullmatch(r"[ -~]{0,512}", description):
        return Meaning("unknown", "invalid_description")
    parsed = _references(" ".join(description.upper().split()))
    if parsed is None:
        return Meaning("unknown", "invalid_reference")
    text, refs = parsed
    marker, residual = _marker(text)
    if not isinstance(code, str):
        return Meaning("unknown", "unsupported_code")
    native = _NATIVE.get(code)
    if code in {"ofx:credit", "ofx:debit"}:
        if (code == "ofx:credit") != (amount_cents > 0):
            return Meaning("unknown", "sign_conflict")
    elif code and marker and native != marker and marker not in _COMPATIBLE.get(code, ()):
        return Meaning("unknown", "conflicting_evidence")
    flow = marker or native
    if not flow:
        return Meaning("unknown", "unknown_flow")
    reference = refs.get("REF", "")
    related = refs.get("ORIGINAL", "")
    if related and (flow not in _OFFSETS or related == reference):
        return Meaning("unknown", "invalid_reference")
    if flow in _TRANSFERS:
        related = refs.get("COUNTERPART", reference)
    elif "COUNTERPART" in refs:
        return Meaning("unknown", "invalid_reference")
    if (flow in _IN and amount_cents < 0) or (flow in _OUT and amount_cents > 0):
        return Meaning("unknown", "sign_conflict")
    reason = "source_marker" if marker else "source_code"
    if flow == "debt_payment":
        match = _BREAKDOWN.fullmatch(residual)
        if not match:
            return Meaning("unknown", "unsupported_breakdown")
        principal, interest = (int(value.replace(".", "")) for value in match.groups())
        if principal + interest != -amount_cents:
            return Meaning("unknown", "unsupported_breakdown")
        return Meaning(flow, reason, reference, principal_cents=principal, interest_cents=interest)

    # OFX falls back to TRNTYPE when both NAME and MEMO are empty.
    if native and text == code.partition(":")[2].upper():
        residual = ""
    words = re.findall(r"[A-Z0-9]+", residual)
    if residual and (not words or not re.fullmatch(r"[A-Z0-9 .&'#-]{1,128}", residual)
                     or _RESERVED.intersection(words)):
        return Meaning("unknown", "conflicting_evidence")
    merchant = " ".join(words) if re.search(r"[A-Z]", residual) else ""
    return Meaning(flow, reason, reference, related, merchant=merchant,
                   interest_cents=-amount_cents if flow == "interest_charge" else 0)
