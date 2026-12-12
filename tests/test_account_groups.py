"""Saved account groups keep selected account lifetimes, not numeric IDs."""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import date

import fitz
import pytest

from app.db import engine, repo_assertions, repo_documents, repo_ledger, repo_statement_reviews
from app.db import repo_account_groups as groups
from app.db.repo_period_policy import PeriodTransitionError
from app.db import repo_statement_expectations as expectations
from app.ingest.schemas import ExtractedStatement
from app.reconcile.adjust import create_adjustment
from app.reconcile.assertions import ledger_balance_cents, scan_assertion_exceptions
from app.reporting.account_groups import report


def _account(conn, name, *, kind="chequing", currency="CAD", active=True, account_id=None):
    account_id = conn.execute(
        "INSERT INTO accounts(id, name, institution, kind, currency, is_active) "
        "VALUES (?, ?, 'Generated Bank', ?, ?, ?) RETURNING id",
        (account_id, name, kind, currency, active),
    ).fetchone()[0]
    token = conn.execute(
        "SELECT incarnation FROM activity_reference_incarnations WHERE account_id=?",
        (account_id,),
    ).fetchone()[0]
    return account_id, token


def test_membership_survives_rename_and_does_not_follow_reused_id(empty_db):
    with engine.write_tx(empty_db) as conn:
        # Current statement policy deliberately prevents physical account deletion.
        # Model a deletable account without that unrelated fixture policy; keep FKs on.
        conn.execute("DROP TRIGGER account_statement_policy_after_account_insert")
        old_id, token = _account(conn, "Generated Cash")
        group_id = groups.create(conn, " Daily accounts ", [token])
        saved = groups.get_group(conn, group_id)
        assert saved is not None
        assert (saved.name, saved.revision, saved.members[0].key) == ("Daily accounts", 1, token)

    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE accounts SET name='Renamed', institution='Renamed Bank' WHERE id=?", (old_id,))
        group = groups.get_group(conn, saved.id)
        assert group is not None
        member = group.members[0]
        assert (member.account_id, member.name, member.institution) == (old_id, "Renamed", "Renamed Bank")
        conn.execute("DELETE FROM accounts WHERE id=?", (old_id,))
        _, replacement = _account(conn, "Replacement", account_id=old_id)

    with engine.read_conn(empty_db) as conn:
        (group,) = groups.list_groups(conn)
        (member,) = group.members
        assert (group.id, group.revision) == (saved.id, 1)
        assert (member.account_id, member.name, member.institution) == (None, "Generated Cash", "Generated Bank")
        assert member.key == token != replacement
        assert not member.is_active
        assert [account.key for account in groups.list_accounts(conn)] == [replacement]
        row = _report(conn, group.id, "2026-03-01").rows[0]
        assert (row.reason, row.asof_date, row.source_document_id, row.signed_cents) == (
            "missing_account", None, None, None,
        )

    with engine.write_tx(empty_db) as conn:
        groups.update(conn, group.id, 1, "With retired account", [token, replacement])
        retained = groups.get_group(conn, group.id)
        assert retained is not None
        assert [member.key for member in retained.members] == [token, replacement]


def test_edit_and_remove_refuse_stale_revisions_and_keep_retired_choices(empty_db):
    with engine.write_tx(empty_db) as conn:
        old_id, old = _account(conn, "Retiring")
        _, current = _account(conn, "Current")
        _, retired_elsewhere = _account(conn, "Inactive elsewhere", active=False)
        group_id = groups.create(conn, "First", [old])
        groups.create(conn, "Straße", [current])
        conn.execute("UPDATE accounts SET is_active=0 WHERE id=?", (old_id,))

        with pytest.raises(groups.Conflict):
            groups.create(conn, "STRASSE", [current])
        with pytest.raises(groups.InvalidSelection):
            groups.update(conn, group_id, 1, "Renamed", [old, retired_elsewhere])
        with pytest.raises(groups.InvalidSelection):
            groups.update(conn, group_id, 1, "Renamed", [old, "a" * 32])
        with pytest.raises(groups.Conflict):
            groups.update(conn, group_id, 1, "STRASSE", [current])
        saved = groups.get_group(conn, group_id)
        assert saved is not None
        assert (saved.name, saved.revision, [member.key for member in saved.members]) == ("First", 1, [old])
        assert not saved.members[0].is_active

        groups.update(conn, group_id, 1, "Renamed", [old, current])
        with pytest.raises(groups.StaleRevision):
            groups.update(conn, group_id, 1, "", [])
        with pytest.raises(groups.StaleRevision):
            groups.remove(conn, group_id, 1)
        saved = groups.get_group(conn, group_id)
        assert saved is not None
        assert (saved.name, saved.revision, [member.key for member in saved.members]) == ("Renamed", 2, [old, current])

        groups.update(conn, group_id, 2, "Renamed", [current])
        with pytest.raises(groups.InvalidSelection):
            groups.update(conn, group_id, 3, "Renamed", [current, old])
        groups.remove(conn, group_id, 3)
        assert groups.get_group(conn, group_id) is None
        assert len(groups.list_groups(conn)) == 1


def _require_monthly_statements(conn, account_id, month):
    policy = expectations.policy_for_month(conn, account_id, month)
    assert policy is not None
    if policy["requirement_mode"] != "required":
        expectations.record_policy(
            conn, account_id=account_id, effective_from_month="2025-01",
            configuration_state="configured", requirement_mode="required", cadence="monthly",
            actor="fixture", reason="generated monthly statements",
        )


def _statement(conn, account_id, day, cents, *, currency="CAD", printed=None, override=False):
    """Generated approved metadata with the real expectation attachment lifecycle."""
    month = day[:7]
    _require_monthly_statements(conn, account_id, month)
    doc = conn.execute(
        "INSERT INTO source_documents(kind, storage_ref, status) VALUES ('statement', ?, 'processed') RETURNING id",
        (f"generated/{account_id}/{day}",),
    ).fetchone()[0]
    printed = cents if printed is None else printed
    conn.execute(
        """INSERT INTO statement_reviews(source_document_id, account_id, period_end_on, period_month,
               opening_balance_cents, closing_balance_cents, currency, activity_kind,
               review_state, reviewed_at, reviewed_by, override_reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'zero_activity', ?, CURRENT_TIMESTAMP, 'fixture', ?)""",
        (doc, account_id, day, month, printed, printed, currency,
         "approved_with_override" if override else "approved", "generated override" if override else None),
    )
    _, attached = expectations.attach_exact_document(conn, doc, actor="fixture", reason="exact metadata")
    assert attached
    expectations.mark_document_reviewed(conn, doc, actor="fixture", reason="generated review")
    repo_assertions.record_assertion(
        conn, account_id=account_id, asof_date=day, asserted_cents=cents,
        source_document_id=doc, statement_period=month,
    )
    return doc


def _post(conn, account_id, day, cents, *, source="test", flow_kind="unknown"):
    category_id = conn.execute(
        "INSERT INTO categories(name, kind) VALUES (?, 'transfer') RETURNING id",
        (f"Generated {account_id} {day}",),
    ).fetchone()[0]
    txn_id = repo_ledger.insert_transaction(
        conn, account_id=account_id, posted_on=day, amount_cents=cents,
        description="Generated balance", counterparty="", source=source,
        external_id=f"{account_id}/{day}", source_document_id=None, source_confidence=1.0,
        flow_kind=flow_kind,
    )
    assert txn_id is not None
    repo_ledger.insert_split(conn, transaction_id=txn_id, category_id=category_id, amount_cents=cents)
    return txn_id


def _report(conn, group_id, through):
    group = groups.get_group(conn, group_id)
    assert group is not None
    return report(conn, group, through=date.fromisoformat(through), home_currency="CAD")


def _row_evidence(conn, group_id, through):
    (row,) = _report(conn, group_id, through).rows
    return row.reason, row.asof_date, row.source_document_id, row.signed_cents


def test_credit_owed_and_overpayment_stay_separate_and_recorded_zero_counts(empty_db):
    with engine.write_tx(empty_db) as conn:
        debt, debt_key = _account(conn, "Debt", kind="credit")
        credit, credit_key = _account(conn, "Overpayment", kind="credit")
        zero, zero_key = _account(conn, "Recorded zero", kind="credit")
        _post(conn, debt, "2026-01-10", -9_500)
        _post(conn, debt, "2026-02-18", 500)
        _post(conn, debt, "2026-02-19", 123)
        _post(conn, credit, "2026-01-10", 500)
        _post(conn, credit, "2026-01-11", 200, source="manual", flow_kind="adjustment")
        debt_doc = _statement(conn, debt, "2026-02-18", -9_000, printed=9_000)
        credit_doc = _statement(conn, credit, "2026-02-14", 700, override=True)
        zero_doc = _statement(conn, zero, "2026-02-17", 0)
        _statement(conn, zero, "2026-03-17", 600)
        group_id = groups.create(conn, "Cards", [debt_key, credit_key, zero_key])

    with engine.read_conn(empty_db) as conn:
        view = _report(conn, group_id, "2026-02-18")
        assert (view.member_count, view.available_count) == (3, 3)
        assert [row.signed_cents for row in view.rows] == [-9_000, 700, 0]
        assert [row.source_document_id for row in view.rows] == [debt_doc, credit_doc, zero_doc]
        assert [row.reason for row in view.rows] == ["available"] * 3
        (total,) = view.totals
        assert (total.currency, total.mode, total.member_count, total.available_count) == ("CAD", "credit", 3, 3)
        assert (total.owed_cents, total.card_credit_cents, total.signed_cents) == (9_000, 700, None)
        assert (total.min_asof_date, total.max_asof_date) == (date(2026, 2, 14), date(2026, 2, 18))


def test_wrong_credit_sign_is_not_flipped_or_included_in_partial_totals(empty_db):
    with engine.write_tx(empty_db) as conn:
        card, key = _account(conn, "Ambiguous debt", kind="credit")
        _post(conn, card, "2026-01-15", -3_000)
        doc = _statement(conn, card, "2026-02-16", 3_000)
        group_id = groups.create(conn, "Card", [key])

    with engine.read_conn(empty_db) as conn:
        view = _report(conn, group_id, "2026-02-28")
        (row,) = view.rows
        assert (row.reason, row.asof_date, row.source_document_id, row.signed_cents) == (
            "unproven_credit_sign", date(2026, 2, 16), doc, None,
        )
        (total,) = view.totals
        assert (total.available_count, total.owed_cents, total.card_credit_cents) == (0, None, None)
        assert (total.min_asof_date, total.max_asof_date) == (None, None)


def test_cash_and_mixed_use_signed_cents_and_do_not_widen_currency_scope(empty_db):
    with engine.write_tx(empty_db) as conn:
        cash, cash_key = _account(conn, "Cash")
        negative, negative_key = _account(conn, "Overdraft", kind="savings")
        debt, debt_key = _account(conn, "Debt", kind="credit")
        foreign, foreign_key = _account(conn, "Foreign", currency="USD")
        mismatch, mismatch_key = _account(conn, "Different reviewed currency")
        blank, blank_key = _account(conn, "Missing reviewed currency")
        _, investment_key = _account(conn, "Investment without a statement", kind="investment")
        inactive_id, inactive_key = _account(conn, "Soon inactive")
        _statement(conn, cash, "2026-02-18", 12_500)
        _statement(conn, negative, "2026-02-14", -500)
        _post(conn, debt, "2026-01-15", -6_000)
        _statement(conn, debt, "2026-02-16", -6_000)
        foreign_doc = _statement(conn, foreign, "2026-02-12", 42_000, currency="USD")
        _statement(conn, mismatch, "2026-02-12", 71_000, currency="USD")
        _statement(conn, blank, "2026-02-12", 72_000, currency="")
        cash_group = groups.create(conn, "Cash", [cash_key, negative_key])
        cross_currency_group = groups.create(conn, "Credit and foreign cash", [debt_key, foreign_key])
        mixed_group = groups.create(conn, "Mixed", [
            cash_key, negative_key, debt_key, foreign_key, mismatch_key, blank_key, investment_key, inactive_key,
        ])
        conn.execute("UPDATE accounts SET is_active=0 WHERE id=?", (inactive_id,))

    with engine.read_conn(empty_db) as conn:
        (cash_total,) = _report(conn, cash_group, "2026-02-28").totals
        assert (cash_total.mode, cash_total.signed_cents) == ("cash", 12_000)
        mixed = _report(conn, mixed_group, "2026-02-28")
        assert (mixed.member_count, mixed.available_count) == (8, 3)
        assert [row.reason for row in mixed.rows] == [
            "available", "available", "available", "unsupported_currency", "unsupported_currency",
            "unsupported_currency", "no_assertion", "inactive_account",
        ]
        assert mixed.rows[3].source_document_id == foreign_doc
        assert all(row.signed_cents is None for row in mixed.rows[3:])
        trusted, unsupported = mixed.totals
        assert (trusted.currency, trusted.mode, trusted.signed_cents) == ("CAD", "signed_net", 6_000)
        assert (trusted.owed_cents, trusted.card_credit_cents) == (None, None)
        assert (trusted.member_count, trusted.available_count) == (7, 3)
        assert (trusted.min_asof_date, trusted.max_asof_date) == (date(2026, 2, 14), date(2026, 2, 18))
        assert (unsupported.currency, unsupported.member_count, unsupported.available_count, unsupported.signed_cents) == (
            "USD", 1, 0, None,
        )
        (domestic, foreign_total) = _report(conn, cross_currency_group, "2026-02-28").totals
        assert (domestic.mode, domestic.signed_cents, domestic.owed_cents) == ("signed_net", -6_000, None)
        assert foreign_total.signed_cents is None


@pytest.mark.parametrize("fault", ["detached", "no_source", "wrong_period", "wrong_end", "wrong_account", "wrong_amount"])
def test_untrusted_newest_candidate_does_not_fall_back(empty_db, fault):
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Cash")
        other, _ = _account(conn, "Elsewhere")
        old_doc = _statement(conn, account, "2026-01-20", 200)
        latest_doc = _statement(conn, account, "2026-02-20", 300)
        group_id = groups.create(conn, "One", [key])
        if fault == "detached":
            _, changed = expectations.detach_document_source(
                conn, latest_doc, actor="fixture", reason="revoked evidence",
            )
            assert changed
        else:
            source = {"no_source": None, "wrong_end": old_doc}.get(fault, latest_doc)
            if fault == "wrong_account":
                source = _statement(conn, other, "2026-02-20", 300)
            repo_assertions.record_assertion(
                conn, account_id=account, asof_date="2026-02-20",
                source_document_id=source, statement_period="2026-01" if fault == "wrong_period" else "2026-02",
                asserted_cents=301 if fault == "wrong_amount" else 300,
            )

    with engine.read_conn(empty_db) as conn:
        (row,) = _report(conn, group_id, "2026-03-01").rows
        assert (row.reason, row.asof_date, row.source_document_id, row.signed_cents) == (
            "untrusted_source", date(2026, 2, 20), None, None,
        )
        (prior,) = _report(conn, group_id, "2026-02-19").rows
        assert (prior.reason, prior.asof_date, prior.source_document_id, prior.signed_cents) == (
            "available", date(2026, 1, 20), old_doc, 200,
        )


def test_failed_membership_replacement_rolls_back_even_if_caller_commits(empty_db):
    with engine.write_tx(empty_db) as conn:
        _, old = _account(conn, "Old")
        _, one = _account(conn, "Replacement one")
        _, two = _account(conn, "Replacement two")
        group_id = groups.create(conn, "Old", [old])
        conn.execute("""CREATE TEMP TRIGGER fail_group_member BEFORE INSERT ON account_group_members
                        WHEN NEW.position=2 BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
            groups.update(conn, group_id, 1, "New", [one, two])
        with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
            groups.create(conn, "Another", [one, two])

    with engine.read_conn(empty_db) as conn:
        (saved,) = groups.list_groups(conn)
        assert (saved.id, saved.name, saved.revision, [m.key for m in saved.members]) == (group_id, "Old", 1, [old])


def test_group_and_member_bounds_fail_closed(empty_db):
    with engine.write_tx(empty_db) as conn:
        keys = [_account(conn, f"Account {i}")[1] for i in range(groups.MAX_MEMBERS + 1)]
        for selection in ([], keys, [keys[0], keys[0]]):
            with pytest.raises(groups.InvalidSelection):
                groups.create(conn, "Selection", selection)
        assert groups.list_groups(conn) == ()
        group_id = groups.create(conn, "Selection", keys[:-1])
        saved = groups.get_group(conn, group_id)
        assert saved is not None
        assert len(saved.members) == groups.MAX_MEMBERS
        for i in range(groups.MAX_GROUPS - 1):
            groups.create(conn, f"Group {i}", keys[:1])
        with pytest.raises(groups.Conflict):
            groups.create(conn, "Overflow", keys[:1])
        assert len(groups.list_groups(conn)) == groups.MAX_GROUPS


def _pending_zero_activity_statement(conn, account, day, cents=0):
    _require_monthly_statements(conn, account, day[:7])
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), f"Generated zero-activity statement ending {day}, closing cents {cents}")
        raw = pdf.tobytes()
    parsed = ExtractedStatement(
        institution="Generated Bank", account_hint="Generated Card", account_last4="0001",
        currency="CAD", period_start_on=f"{day[:7]}-01", period_end_on=day, statement_issued_on=day,
        opening_balance_cents=cents, closing_balance_cents=cents, zero_activity=True,
        declared_page_count=1, observed_page_count=1, extracted_page_count=1,
        declared_row_count=0, confidence=0.99,
    )
    doc = repo_documents.insert_source_document(
        conn, kind="statement", original_name="generated.pdf", storage_ref=f"pending/{account}/{day}",
        sha256=hashlib.sha256(raw).hexdigest(), mime_type="application/pdf",
    )
    extraction = repo_documents.insert_extraction(
        conn, source_document_id=doc, doc_kind="statement", extracted_json=parsed.model_dump_json(),
        confidence=0.99, external_id="", proposed_account_id=account, proposed_category_id=None,
        review_status="pending",
    )
    envelope = repo_statement_reviews.create_from_extraction(
        conn, source_document_id=doc, extraction_id=extraction, account_id=account, parsed=parsed,
        raw=raw, actor="fixture",
    )
    return doc, envelope.review


def _approve(conn, review):
    approved, _ = repo_statement_reviews.approve(
        conn, review["id"], expected_revision=review["revision"], actor="fixture", reason="generated review",
    )
    assert approved["review_state"] == "approved"
    return approved


def _correct_closing_date(conn, review, day, *, cents=None):
    values = {"period_start_on": f"{day[:7]}-01", "period_end_on": day, "statement_issued_on": day}
    if cents is not None:
        values.update(opening_balance_cents=cents, closing_balance_cents=cents)
    reopened = repo_statement_reviews.update_metadata(
        conn, review["id"], expected_revision=review["revision"], actor="fixture", reason="date correction",
        source_page=1, values=values,
    )
    assert reopened["review_state"] == "pending"
    return reopened


@pytest.mark.parametrize("adjustment_date", ["2026-02-16", "2026-01-16"], ids=["same-date", "carried-forward"])
def test_assertion_derived_adjustment_cannot_prove_card_credit(empty_db, adjustment_date):
    closing_date = "2026-02-16"
    with engine.write_tx(empty_db) as conn:
        card, key = _account(conn, "Ambiguous card", kind="credit")
        _post(conn, card, "2026-01-10", -3_000)
        group_id = groups.create(conn, "Card", [key])
        if adjustment_date != closing_date:
            _, earlier = _pending_zero_activity_statement(conn, card, adjustment_date, 3_000)
            _approve(conn, earlier)
        doc, review = _pending_zero_activity_statement(conn, card, closing_date, 3_000)
        _approve(conn, review)
        before = _report(conn, group_id, "2026-02-28").rows[0]
        assert (before.reason, before.source_document_id) == ("unproven_credit_sign", doc)
        with pytest.raises(PeriodTransitionError):
            create_adjustment(conn, account_id=card, asof_date=adjustment_date)
        assert ledger_balance_cents(conn, card, closing_date) == -3_000
        # Historical adjustments can predate the writer's independent-sign check.
        _post(conn, card, adjustment_date, 6_000, source="adjustment", flow_kind="adjustment")

    with engine.read_conn(empty_db) as conn:
        # The real unfiltered reconciliation balance ties; it is not independent proof.
        assert ledger_balance_cents(conn, card, closing_date) == 3_000
        view = _report(conn, group_id, "2026-02-28")
        (row,) = view.rows
        assert (row.reason, row.asof_date, row.source_document_id, row.signed_cents) == (
            "unproven_credit_sign", date.fromisoformat(closing_date), doc, None,
        )
        (total,) = view.totals
        assert (view.available_count, total.owed_cents, total.card_credit_cents) == (0, None, None)


def test_independent_card_debt_survives_multiple_prior_assertion_adjustments(empty_db):
    with engine.write_tx(empty_db) as conn:
        card, key = _account(conn, "Card with prior adjustments", kind="credit")
        _post(conn, card, "2026-01-10", -3_000)
        group_id = groups.create(conn, "Card", [key])
        for day, cents, adjustment_cents in [("2026-01-16", 1_000, 4_000), ("2026-02-16", 3_000, 2_000)]:
            _, pending = _pending_zero_activity_statement(conn, card, day, cents)
            _approve(conn, pending)
            with pytest.raises(PeriodTransitionError):
                create_adjustment(conn, account_id=card, asof_date=day)
            _post(conn, card, day, adjustment_cents, source="adjustment", flow_kind="adjustment")
            assert ledger_balance_cents(conn, card, day) == cents
        doc, pending = _pending_zero_activity_statement(conn, card, "2026-03-16", -3_000)
        _approve(conn, pending)

    with engine.read_conn(empty_db) as conn:
        assert ledger_balance_cents(conn, card, "2026-03-16") == 3_000
        assert _row_evidence(conn, group_id, "2026-03-31") == ("available", date(2026, 3, 16), doc, -3_000)
        (total,) = _report(conn, group_id, "2026-03-31").totals
        assert (total.owed_cents, total.card_credit_cents) == (3_000, 0)


def test_approval_then_reopening_uses_exact_document_not_aggregate_lifecycle(empty_db):
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Generated card", kind="credit")
        _statement(conn, account, "2026-01-17", 0)
        group_id = groups.create(conn, "One", [key])
        doc, review = _pending_zero_activity_statement(conn, account, "2026-02-15")
        approved = _approve(conn, review)
        second, _ = _pending_zero_activity_statement(conn, account, "2026-02-20")
        expectations.attach_exact_document(conn, second, actor="fixture", reason="new evidence")
        link = expectations.active_link_for_document(conn, doc)
        assert link is not None and link["lifecycle_state"] == "received"

    with engine.read_conn(empty_db) as conn:
        (row,) = _report(conn, group_id, "2026-02-20").rows
        assert (row.signed_cents, row.source_document_id) == (0, doc)

    with engine.write_tx(empty_db) as conn:
        reopened = repo_statement_reviews.update_metadata(
            conn, approved["id"], expected_revision=approved["revision"], actor="fixture", reason="correction",
            source_page=1, values={"statement_issued_on": "2026-02-16"},
        )
        assert reopened["review_state"] == "pending"
        assert expectations.active_link_for_document(conn, doc) is not None

    with engine.read_conn(empty_db) as conn:
        (row,) = _report(conn, group_id, "2026-02-20").rows
        assert (row.reason, row.asof_date, row.source_document_id, row.signed_cents) == (
            "untrusted_source", date(2026, 2, 15), None, None,
        )


@pytest.mark.parametrize("corrected", ["2026-02-19", "2026-01-31", "2026-02-21"], ids=[
    "backward", "backward-across-months", "forward",
])
def test_reapproval_replaces_superseded_closing_date(empty_db, corrected):
    original = "2026-02-20"
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Cash")
        prior_doc = _statement(conn, account, "2026-01-05", 100)
        group_id = groups.create(conn, "One", [key])
        doc, pending = _pending_zero_activity_statement(conn, account, original, 300)
        approved = _approve(conn, pending)
        assert _row_evidence(conn, group_id, original) == ("available", date(2026, 2, 20), doc, 300)
        pending = _correct_closing_date(conn, approved, corrected, cents=250)
        assert _row_evidence(conn, group_id, original) == ("untrusted_source", date(2026, 2, 20), None, None)
        _approve(conn, pending)

    with engine.read_conn(empty_db) as conn:
        by_day = {
            r["asof_date"]: (r["source_document_id"], r["asserted_cents"])
            for r in repo_assertions.list_assertions(conn, account_id=account)
        }
        assert by_day[original] == (doc, 300)  # the writer retained the superseded key
        assert by_day[corrected] == (doc, 250)
        checks = scan_assertion_exceptions(conn, account_id=account)
        assert {check.asof_date for check in checks} == {corrected, "2026-01-05"}
        february = scan_assertion_exceptions(conn, account_id=account, month="2026-02")
        assert [check.asof_date for check in february] == ([corrected] if corrected.startswith("2026-02") else [])
        assert _row_evidence(conn, group_id, "2026-01-30") == ("available", date(2026, 1, 5), prior_doc, 100)
        current = ("available", date.fromisoformat(corrected), doc, 250)
        assert _row_evidence(conn, group_id, corrected) == current
        assert _row_evidence(conn, group_id, "2026-03-01") == current
        if corrected > original:
            assert _row_evidence(conn, group_id, original) == ("untrusted_source", date(2026, 2, 20), None, None)


def test_newer_valid_assertion_wins_after_older_correction_is_verified(empty_db):
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Cash")
        group_id = groups.create(conn, "One", [key])
        doc, pending = _pending_zero_activity_statement(conn, account, "2026-02-20", 300)
        approved = _approve(conn, pending)
        _approve(conn, _correct_closing_date(conn, approved, "2026-02-10", cents=250))
        other_doc, other_pending = _pending_zero_activity_statement(conn, account, "2026-02-15", 400)
        _approve(conn, other_pending)

    with engine.read_conn(empty_db) as conn:
        assert _row_evidence(conn, group_id, "2026-02-14") == ("available", date(2026, 2, 10), doc, 250)
        assert _row_evidence(conn, group_id, "2026-02-20") == ("available", date(2026, 2, 15), other_doc, 400)


def test_only_previously_approved_dates_are_retired_after_multiple_corrections(empty_db):
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Cash")
        group_id = groups.create(conn, "One", [key])
        doc, pending = _pending_zero_activity_statement(conn, account, "2026-02-20", 300)
        approved = _approve(conn, pending)
        draft = _correct_closing_date(conn, approved, "2026-02-18", cents=280)
        approved = _approve(conn, _correct_closing_date(conn, draft, "2026-02-17", cents=260))
        _approve(conn, _correct_closing_date(conn, approved, "2026-02-16", cents=250))
        assert _row_evidence(conn, group_id, "2026-02-20") == ("available", date(2026, 2, 16), doc, 250)

        # A valid-looking key naming the same document is still not certified by
        # the history if that matching date and amount never received approval.
        repo_assertions.record_assertion(
            conn, account_id=account, asof_date="2026-02-18", source_document_id=doc,
            statement_period="2026-02", asserted_cents=280,
        )

    with engine.read_conn(empty_db) as conn:
        assert _row_evidence(conn, group_id, "2026-02-20") == ("untrusted_source", date(2026, 2, 18), None, None)
        checks = scan_assertion_exceptions(conn, account_id=account)
        assert {check.asof_date for check in checks} == {"2026-02-18", "2026-02-16"}


@pytest.mark.parametrize("loss", ["reopened", "detached", "archived", "overwritten"])
def test_missing_verified_replacement_never_falls_back_to_other_evidence(empty_db, loss):
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Cash")
        group_id = groups.create(conn, "One", [key])
        _statement(conn, account, "2026-01-31", 100)
        doc, pending = _pending_zero_activity_statement(conn, account, "2026-02-20", 300)
        approved = _approve(conn, pending)
        replacement = _approve(conn, _correct_closing_date(conn, approved, "2026-02-19", cents=250))
        assert _row_evidence(conn, group_id, "2026-02-19") == ("available", date(2026, 2, 19), doc, 250)
        if loss == "reopened":
            _correct_closing_date(conn, replacement, "2026-02-18")
        elif loss == "detached":
            _, detached = expectations.detach_document_source(conn, doc, actor="fixture", reason="revoked evidence")
            assert detached
        elif loss == "archived":
            repo_statement_reviews.archive_source(conn, doc, actor="fixture", reason="revoked evidence")
        else:
            # A different document corrects to the same key. Its current assertion
            # cannot stand in for the first document's now missing replacement.
            other, pending = _pending_zero_activity_statement(conn, account, "2026-02-21", 500)
            approved = _approve(conn, pending)
            _approve(conn, _correct_closing_date(conn, approved, "2026-02-19"))
            assert _row_evidence(conn, group_id, "2026-02-19") == ("available", date(2026, 2, 19), other, 500)

    with engine.read_conn(empty_db) as conn:
        checks = scan_assertion_exceptions(conn, account_id=account)
        assert any(check.asof_date == "2026-02-20" for check in checks)
        for through in ("2026-02-20", "2026-03-01"):
            assert _row_evidence(conn, group_id, through) == ("untrusted_source", date(2026, 2, 20), None, None)


@pytest.mark.parametrize("loss", ["missing", "wrong_sign", "wrong_period", "fractional"])
def test_invalid_replacement_cannot_retire_a_balance_finding(empty_db, loss):
    with engine.write_tx(empty_db) as conn:
        account, _ = _account(conn, "Cash")
        doc, pending = _pending_zero_activity_statement(conn, account, "2026-02-19")
        approved = _approve(conn, pending)
        _approve(conn, _correct_closing_date(conn, approved, "2026-02-20", cents=250))
        if loss == "missing":
            conn.execute("DELETE FROM account_balance_assertions WHERE account_id=? AND asof_date='2026-02-20'",
                         (account,))
        elif loss == "fractional":
            conn.execute("UPDATE account_balance_assertions SET asserted_cents=250.5 "
                         "WHERE account_id=? AND asof_date='2026-02-20'", (account,))
        else:
            repo_assertions.record_assertion(
                conn, account_id=account, asof_date="2026-02-20", source_document_id=doc,
                statement_period="2026-01" if loss == "wrong_period" else "2026-02",
                asserted_cents=-250 if loss == "wrong_sign" else 250,
            )
        checks = scan_assertion_exceptions(conn, account_id=account)
        original, = [check for check in checks if check.asof_date == "2026-02-19"]
        assert original.reason_code == "statement_evidence_changed"


def test_projection_uses_one_wal_snapshot_across_assertion_and_active_source_read(empty_db):
    with engine.write_tx(empty_db) as conn:
        account, key = _account(conn, "Cash")
        doc = _statement(conn, account, "2026-02-20", 300)
        group_id = groups.create(conn, "One", [key])

    changes = []

    def detach_on_active_source_read(sql):
        if "SELECT link.*, expectation.account_id" in sql and not changes:
            with engine.write_tx(empty_db) as writer:
                _, changed = expectations.detach_document_source(
                    writer, doc, actor="fixture", reason="concurrent revocation",
                )
            changes.append(changed)

    with engine.read_conn(empty_db) as conn:
        group = groups.get_group(conn, group_id)
        assert group is not None
        conn.set_trace_callback(detach_on_active_source_read)
        view = report(conn, group, through=date(2026, 2, 20), home_currency="CAD")
        conn.set_trace_callback(None)
        assert changes == [True]
        assert view.rows[0].signed_cents == 300
        assert not conn.in_transaction
        assert report(conn, group, through=date(2026, 2, 20), home_currency="CAD").rows[0].signed_cents is None
