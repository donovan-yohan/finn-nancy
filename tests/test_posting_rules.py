"""Generated source descriptions, not merchant or category classification."""
import hashlib
import re
from dataclasses import FrozenInstanceError

import pytest

from app.reconcile.posting_rules import Meaning, classify, reference_hash


def test_purchase_marker_leaves_only_a_comparison_key():
    result = classify("  Pos  Purchase Corner Shop  ", -1)
    assert result == Meaning("purchase", "source_marker", merchant="CORNER SHOP")
    with pytest.raises(FrozenInstanceError):
        setattr(result, "flow", "income")
    assert classify("Corner Shop", -1) == Meaning("unknown", "unknown_flow")


@pytest.mark.parametrize(("description", "cents", "flow"), [
    ("POS PURCHASE CORNER SHOP", -1234, "purchase"),
    ("CARD PURCHASE MARKET", -100, "purchase"),
    ("CARD SALE", -500, "purchase"),
    ("DEBIT CARD PURCHASE COFFEE CO", -25, "purchase"),
    ("PAYROLL DEPOSIT EXAMPLE", 10001, "income"),
    ("BANK FEE", -500, "fee"),
    ("SERVICE FEE", -500, "fee"),
    ("MONTHLY FEE", -500, "fee"),
    ("MONTHLY ACCOUNT FEE", -500, "fee"),
    ("INTEREST EARNED", 53, "interest"),
    ("EARNED INTEREST", 53, "interest"),
    ("INTEREST CHARGE", -53, "interest_charge"),
    ("INTEREST CHARGED", -53, "interest_charge"),
    ("LOAN DRAW", 12000, "debt_draw"),
    ("DEBT DRAW", 12000, "debt_draw"),
    ("ATM WITHDRAWAL", -2000, "withdrawal"),
    ("REFUND", 50, "refund"),
    ("REIMBURSEMENT", 50, "reimbursement"),
    ("REVERSAL", 50, "reversal"),
])
def test_source_markers_require_their_documented_direction(description, cents, flow):
    assert classify(description, cents).flow == flow
    assert classify(description, -cents) == Meaning("unknown", "sign_conflict")


@pytest.mark.parametrize(("description", "flow"), [
    ("TRANSFER", "internal_transfer"),
    ("INTERNAL TRANSFER", "internal_transfer"),
    ("CARD PAYMENT", "card_payment"),
    ("CREDIT CARD PAYMENT", "card_payment"),
    ("INVESTMENT TRANSFER", "investment_transfer"),
])
def test_either_leg_is_typed_but_no_link_is_invented(description, flow):
    for amount in (12345, -12345):
        assert classify(description, amount) == Meaning(flow, "source_marker")


@pytest.mark.parametrize("amount", [0, True, False, -1.0, "-1", None, 2**63, -(2**63)])
def test_nonzero_signed_integer_cents_only(amount):
    assert classify("TRANSFER", amount) == Meaning("unknown", "invalid_amount")


@pytest.mark.parametrize("text", [
    "", "GENERATED CAFE ORIGINAL", "GROCERIES", "INCOME", "CREDIT", "DEBIT", "INTEREST",
    "PAYROLL", "DEPOSIT", "BILL PAYMENT", "BILL PAYMENT CARD COMPANY", "AUTOPAY",
    "E-TRANSFER TO SHOP", "TRANSFER TO PERSON", "CARD PAYMENT REMINDER",
    "MEMO: POS PURCHASE SHOP", "INVOICE FOR PAYROLL DEPOSIT EXAMPLE", "NOT A REFUND",
    "REFUND SERVICES LTD", "INTEREST EARNED ESTIMATE", "ATM WITHDRAWAL FEE",
    "POS PURCHASED GOODS", "CARDS PURCHASE STORE", "POS PURCHASE SHOP REFUND",
    "POS PURCHASE SHOP - REVERSAL", "CARD PURCHASE DECLINED", "CARD SALE PENDING",
    "POS PURCHASE SHOP\nBANK FEE", "POS PURCHASE SHOP — REFUND", "POS PURCHASE BEFORE\x00AFTER",
    "PAYROLL DEPOSIT RETURNED", "PAYROLL DEPOSIT EXAMPLE REIMBURSEMENT",
    "POS PURCHASE CARD PAYMENT", "CARD PURCHASE ACCOUNT TRANSFER", "CARD PURCHASE MEMO: SHOP",
    "POS PURCHASE WAS REFUNDED", "PAYROLL DEPOSIT ESTIMATE", "PAYROLL DEPOSIT FAILED",
    "POS PURCHASE SHOP REJECTED", "CARD SALE DISPUTED", "POS PURCHASE PRE-AUTHORIZED",
    "POS PURCHASE SHOP COUNTERPART ABC123", "POS PURCHASE SHOP REFERENCE ABC123",
    "POS PURCHASE SHOP — MEMO", "CARD PURCHASE — POS PURCHASE SHOP", "CARD PURCHASE !!!",
    "CARD PURCHASE ...", "POS PURCHASE SHOP " + "X" * 512 + " REFUND",
])
def test_free_text_or_competing_markers_never_establish_a_flow(text):
    for cents in (-100, 100):
        assert classify(text, cents).flow == "unknown"


def test_token_boundaries_preserve_distinct_merchant_comparison_keys():
    assert classify("CARD PURCHASE COFFEE #17", -12).merchant == "COFFEE 17"
    assert classify("POS PURCHASE Coffee #18", -12).merchant == "COFFEE 18"
    assert classify("POS PURCHASE 0002", -12).merchant == ""


def test_reference_hash_normalizes_case_and_outer_spaces_without_merging_ids():
    refs = ["JANSALE", "JAN-SALE", "JAN_SALE", "001234", "1234"]
    digests = {reference_hash(ref) for ref in refs}
    assert len(digests) == len(refs)
    assert all(re.fullmatch("[0-9a-f]{64}", digest) for digest in digests)
    # Existing bank sidecars must still compare equal after an upgrade.
    historical = hashlib.sha256(b"posting-reference:v1:JANSALE").hexdigest()
    assert reference_hash("  jAnSale ") == reference_hash("JANSALE") == historical


@pytest.mark.parametrize("value", [
    None, 12345, "", "   ", "A", "000000", "UNKNOWN", "NOTPROVIDED", "NULL", "NONE",
    "NOT-PROVIDED", "NOT_PROVIDED", "NOT_AVAILABLE", "XXXXXX",
    "AB 123", "AB\n123", "ABC1\n", "REF:SALE123", "ABC123!", "ＪANSALE", "A" * 65,
])
def test_unusable_references_are_not_matching_keys(value):
    assert reference_hash(value) == ""


@pytest.mark.parametrize("offset", ["refund", "reimbursement", "reversal"])
def test_offsets_keep_their_own_identity_separate_from_the_original(offset):
    sale = classify("CARD PURCHASE MARKET REF:JANSALE", -123)
    assert sale == Meaning("purchase", "source_marker", reference=reference_hash("JANSALE"),
                           merchant="MARKET")
    original_only = classify(f"{offset} ORIGINAL:jansale", 123)
    assert original_only == Meaning(offset, "source_marker", related=sale.reference)
    both = classify(f"{offset} REF:OFFSET01 ORIGINAL:JANSALE", 123)
    assert both == classify(f"{offset} ORIGINAL:JANSALE REF:OFFSET01", 123)
    assert both.reference == reference_hash("OFFSET01")
    assert both.related == sale.reference != both.reference
    assert classify(f"{offset} REF:OFFSET01", 123).related == ""


def test_transfer_uses_explicit_counterpart_before_shared_reference():
    shared = classify("TRANSFER REF:TR00123", -100)
    assert shared.flow == "internal_transfer"
    assert shared.related == shared.reference == reference_hash("TR00123")
    payment = classify("CARD PAYMENT REF:PAY0001", 100)
    assert payment.related == payment.reference == reference_hash("PAY0001")
    leg = classify("CARD PAYMENT REF:OWN001 COUNTERPART:PAY0001", -100)
    assert leg.reference == reference_hash("OWN001")
    assert leg.related == payment.reference


@pytest.mark.parametrize("text", [
    "CARD PURCHASE MARKET REF:", "CARD PURCHASE REF:SALE111 MARKET", "TRANSFER REF:000000",
    "CARD PURCHASE MARKET REF:SALE111 REF:SALE112", "TRANSFER REF:TR00123 REF:TR00123",
    "CARD PURCHASE MARKET ORIGINAL:SALE111", "CARD PURCHASE MARKET COUNTERPART:SALE111",
    "REIMBURSEMENT COUNTERPART:SALE111", "REFUND REF:SALE111 ORIGINAL:sale111",
    "TRANSFER ORIGINAL:SALE111", "REVERSAL ORIGINAL:SALE111 ORIGINAL:SALE112",
    "REFUND ORIGINAL:AB CD", "TRANSFER REF:AB123!", "REF:SALE111 POS PURCHASE SHOP",
])
def test_malformed_or_conflicting_reference_never_leaves_partial_evidence(text):
    for amount in (-123, 123):
        result = classify(text, amount)
        assert result == Meaning("unknown", "invalid_reference")


@pytest.mark.parametrize(("code", "cents", "flow"), [
    ("plaid:purchase", -42, "purchase"), ("ofx:pos", -42, "purchase"),
    ("ofx:fee", -15, "fee"), ("ofx:srvchg", -15, "fee"),
    ("plaid:bank charge", -15, "fee"), ("plaid:refund", 42, "refund"),
])
def test_native_code_is_evidence_independent_of_merchant(code, cents, flow):
    text = "Generated Cafe Original REF:R001"
    assert classify(text, cents).flow == "unknown"
    assert classify(text, cents, code=code) == Meaning(
        flow, "source_code", reference_hash("R001"), merchant="GENERATED CAFE ORIGINAL"
    )
    assert classify(text, -cents, code=code) == Meaning("unknown", "sign_conflict")


@pytest.mark.parametrize("code", [
    "purchase", "merchant:purchase", "category:FOOD_AND_DRINK", "plaid:food_and_drink",
    "ofx:atm", "ofx:int", "ofx:directdep", "ofx:credit", "ofx:debit", "ofx:payment",
    "plaid:bill payment", "plaid:cash", "plaid:interest", "plaid:purchase pending",
])
def test_ambiguous_or_unsupported_code_does_not_identify_a_flow(code):
    for amount in (250, -250):
        assert classify("Provider Name", amount, code=code).flow == "unknown"


def test_direction_and_consistent_source_code_do_not_replace_the_marker():
    marker = classify("POS PURCHASE SHOP", -23)
    assert classify("POS PURCHASE SHOP", -23, code="ofx:pos") == marker
    assert classify("POS PURCHASE SHOP", -23, code="ofx:debit") == marker
    assert classify("POS PURCHASE SHOP", -23, code="ofx:credit").flow == "unknown"
    assert classify("PAYROLL DEPOSIT SHOP", 23, code="ofx:credit").flow == "income"
    assert classify("PAYROLL DEPOSIT SHOP", 23, code="ofx:debit").flow == "unknown"


@pytest.mark.parametrize(("code", "text", "flow"), [
    ("ofx:pos", "POS", "purchase"), ("ofx:fee", "FEE", "fee"),
    ("ofx:srvchg", "SRVCHG", "fee"), ("plaid:purchase", "PURCHASE", "purchase"),
])
def test_native_type_echo_is_not_a_merchant_or_an_independent_marker(code, text, flow):
    assert classify(text, -81, code=code) == Meaning(flow, "source_code")
    assert classify(text, -81).flow == "unknown"


@pytest.mark.parametrize(("code", "text", "amount", "flow"), [
    ("ofx:atm", "ATM WITHDRAWAL", -300, "withdrawal"),
    ("ofx:directdep", "PAYROLL DEPOSIT EXAMPLE", 100, "income"),
    ("ofx:int", "INTEREST CHARGE", -20, "interest_charge"),
    ("plaid:interest", "INTEREST EARNED", 20, "interest"),
    ("ofx:xfer", "TRANSFER REF:TR00123", -500, "internal_transfer"),
    ("plaid:transfer", "TRANSFER REF:TR00123", 500, "internal_transfer"),
])
def test_ambiguous_codes_require_compatible_explicit_markers(code, text, amount, flow):
    assert classify(text, amount, code=code).flow == flow
    assert classify("PLAIN NAME", amount, code=code).flow == "unknown"
    assert classify("CARD PAYMENT", amount, code=code).flow == "unknown"


@pytest.mark.parametrize(("text", "amount", "code"), [
    ("BANK FEE", -35, "plaid:purchase"), ("CARD SALE SHOP", -35, "ofx:fee"),
    ("PAYROLL DEPOSIT SHOP", 35, "plaid:refund"), ("REFUND", 35, "plaid:purchase"),
    ("BILL PAYMENT", -35, "ofx:pos"), ("TRANSFER REF:TR123", -35, "plaid:purchase"),
    ("CARD PAYMENT", -35, "plaid:purchase"), ("REFUND SHOP", -35, "ofx:pos"),
    ("SHOP PENDING", -35, "plaid:purchase"), ("POS PURCHASE SHOP", -35, "plaid:bill payment"),
    ("SHOP - CASH ADVANCE", -35, "plaid:purchase"), ("PLAIN NAME REVERSAL", -35, "ofx:pos"),
    ("POS PURCHASE PURCHASE", -35, "plaid:purchase"), ("CARD PURCHASE POS", -35, "ofx:pos"),
])
def test_neither_code_nor_marker_wins_a_conflict(text, amount, code):
    assert classify(text, amount, code=code) == Meaning("unknown", "conflicting_evidence")


@pytest.mark.parametrize(("principal", "interest", "amount", "expected"), [
    ("100.00", "10.00", -11000, (10000, 1000)),
    ("0.29", "0.07", -36, (29, 7)),
    ("1.01", "0.00", -101, (101, 0)),
    ("0.00", "0.01", -1, (0, 1)),
    ("89999999999999.99", "0.01", -9000000000000000, (8999999999999999, 1)),
])
def test_loan_payment_requires_two_exact_nonnegative_components(principal, interest, amount, expected):
    text = f"LOAN PAYMENT PRINCIPAL {principal} INTEREST {interest} REF:LOAN0001"
    result = classify(text, amount)
    assert result == Meaning("debt_payment", "source_marker", reference_hash("LOAN0001"),
                             principal_cents=expected[0], interest_cents=expected[1])
    assert classify(text, -amount) == Meaning("unknown", "sign_conflict")
    assert classify(text, amount, code="plaid:purchase") == Meaning("unknown", "conflicting_evidence")


@pytest.mark.parametrize("components", [
    "", "PRINCIPAL 110.00", "INTEREST 110.00", "PRINCIPAL 99.99 INTEREST 10.00",
    "PRINCIPAL 100.00 INTEREST 10.01", "PRINCIPAL 100 INTEREST 10",
    "PRINCIPAL 100.0 INTEREST 10.00", "PRINCIPAL 100.001 INTEREST 9.999",
    "PRINCIPAL -1.00 INTEREST 111.00", "PRINCIPAL +100.00 INTEREST 10.00",
    "PRINCIPAL 1e2 INTEREST 10.00", "PRINCIPAL NaN INTEREST 10.00",
    "PRINCIPAL 100.00 INTEREST 10.00 INTEREST 0.00", "PRINCIPAL 100.00 INTEREST 10.00 FEE 0.00",
    "PRINCIPAL 100.00 INTEREST 10.00 ESTIMATE", "PRINCIPAL " + "0" * 100 + "100.00 INTEREST 10.00",
])
def test_unsupported_loan_breakdown_releases_no_partial_split(components):
    assert classify(f"LOAN PAYMENT {components}", -11000) == Meaning("unknown", "unsupported_breakdown")
