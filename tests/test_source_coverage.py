"""Generated source coverage, read back through query-only SQLite connections."""
import json
from datetime import UTC, datetime

import httpx
import pytest

from app.banking.client import BankingError
from app.banking.service import CONSENT_VERSION
from app.db import engine, repo_close, repo_statement_expectations as expectations
from app.reporting.intake_coverage import coverage
from app.reporting.source_coverage import source_coverage
from tests.test_banking_feed import banking, row  # noqa: F401
from tests.test_statement_expectations import _account, _prepare, _required_policy, _statement_document


NOW = int(datetime(2026, 7, 1, 12, tzinfo=UTC).timestamp())
AUDIT = dict(actor="test:coverage", reason="private-canary")


def _read(db, month="2026-06", now=NOW):
    with engine.read_conn(db, read_only=True) as conn:
        conn.execute("BEGIN")
        result = source_coverage(conn, month, now=now)
        assert conn.in_transaction and conn.total_changes == 0
        assert "private-canary" not in json.dumps(result)
        return result


def test_virtual_and_frozen_expectations_count_active_documents_once(empty_db):
    with engine.write_tx(empty_db) as conn:
        account = _account(conn, name="private-canary")
        policy = _required_policy(conn, account, cadence="quarterly", anchor_month=6)
        _account(conn, name="Cash", kind="cash")
    assert _read(empty_db, "2026-05") == []
    [virtual] = _read(empty_db)
    assert virtual["source"] == "statement" and virtual["account_id"] == account
    assert (virtual["start_on"], virtual["end_on"]) == ("2026-06-01", "2026-06-30")
    assert not virtual["materialized"] and virtual["expectation_id"] is None
    assert virtual["status"] == "expected" and not virtual["complete"]
    assert virtual["action_href"] is virtual["last_success_at"] is None
    with engine.write_tx(empty_db) as conn:
        saved = _prepare(conn, account, "2026-06")
        expectations.record_policy(conn, account_id=account, effective_from_month="2026-06",
                                   configuration_state="configured", requirement_mode="no_statement",
                                   cadence="none", **AUDIT)
        docs = [_statement_document(conn, account_id=account, period="2026-06", ref=f"private-canary{i}",
                                    match_status="ignored")[0] for i in range(2)]
        conn.execute("""INSERT INTO statement_reviews
            (account_id,source_document_id,period_month,period_start_on,period_end_on)
            VALUES (?,?,'2026-06','2026-05-17','2026-06-16')""", (account, docs[0]))
        for doc in docs:
            expectations.attach_document(conn, saved["id"], doc, actor="test", reason="private-canary")
    [received] = _read(empty_db)
    assert received["materialized"] and received["expectation_id"] == saved["id"]
    assert received["policy_id"] == policy["id"] and received["source_document_ids"] == docs
    assert received["documents"][0]["period_start_on"] == "2026-05-17"
    assert received["documents"][0]["period_end_on"] == "2026-06-16"
    assert received["lifecycle_state"] == "received" and not received["complete"]
    with engine.write_tx(empty_db) as conn:
        link = expectations.active_link_for_document(conn, docs[0])
        assert link is not None
        expectations.detach_document(conn, link["id"], **AUDIT)
        expectations.mark_reviewed(conn, saved["id"], **AUDIT)
        expectations.mark_reconciled(conn, saved["id"], **AUDIT)
    [reconciled] = _read(empty_db)
    assert reconciled["status"] == "reconciled" and reconciled["complete"]
    assert reconciled["source_document_ids"] == [docs[1]]
    assert reconciled["last_success_at"].endswith("Z")
    with engine.write_tx(empty_db) as conn:
        expectations.unreconcile(conn, saved["id"], **AUDIT)
    [reopened] = _read(empty_db)
    assert reopened["status"] == "reviewed" and not reopened["complete"]
    assert reopened["last_success_at"] == reconciled["last_success_at"]


@pytest.mark.parametrize('start, end, full', [
    ('2026-06-01', '2026-06-30', True),
    ('2026-06-15', '2026-06-30', False),
    ('2026-05-18', '2026-06-17', False),
    (None, None, False),
])
def test_statement_lifecycle_alone_does_not_prove_calendar_coverage(empty_db, start, end, full):
    with engine.write_tx(empty_db) as conn:
        account = _account(conn, name='Generated card', kind='credit')
        _required_policy(conn, account)
        saved = _prepare(conn, account, '2026-06')
        doc, _ = _statement_document(conn, account_id=account, period='2026-06', ref='test', match_status='ignored')
        conn.execute("""INSERT INTO statement_reviews
            (account_id,source_document_id,period_month,period_start_on,period_end_on)
            VALUES (?,?,'2026-06',?,?)""", (account, doc, start, end))
        expectations.attach_document(conn, saved['id'], doc, **AUDIT)
        expectations.mark_reviewed(conn, saved['id'], **AUDIT)
        expectations.mark_reconciled(conn, saved['id'], **AUDIT)
    with engine.read_conn(empty_db, read_only=True) as conn:
        report = coverage(conn, '2026-06', 'CAD', now=NOW)
    [source] = report['sources']
    assert source['status'] == 'reconciled' and source['complete']
    assert report['complete'] is full and source['blocking'] is not full
    assert source['reason'] == ('requirement_met' if full else 'partial_period')


def _page(cursor, *added):
    return dict(added=list(added), modified=[], removed=[], next_cursor=cursor, has_more=False)


def test_failed_window_preserves_last_success_until_a_real_recovery(banking):
    service, connection, account, pages, calls = banking
    service.sync_clock = lambda: NOW
    [initial] = _read(service.db_path)
    assert initial["source"] == "bank" and initial["account_id"] == account
    assert initial["connection_id"] == connection and initial["included"]
    assert initial["status"] == "never_synced" and initial["last_success_at"] is None
    pages[0] = _page("")
    service.sync(connection)
    [waiting] = _read(service.db_path)
    assert waiting["status"] == "not_ready" and waiting["retry_at"] == "2026-07-01T12:15:00Z"
    assert waiting["last_success_at"] is waiting["action_href"] is None
    pages.append(_page("private-canary"))
    service.sync(connection)
    [empty] = _read(service.db_path)
    assert empty["last_success_at"] == "2026-07-01T12:00:00Z"
    assert not empty["complete"] and empty["status"] == "insufficient_history"
    pages.append(_page("invalid", row(amount="1.001", transaction_id="private-canary")))
    with pytest.raises(BankingError, match="invalid_provider_transaction"):
        service.sync(connection)
    [failed] = _read(service.db_path)
    assert failed["status"] == "sync_failed" and failed["reason"] == "invalid_transaction"
    assert failed["retry_at"] == "2026-07-01T12:15:00Z" and failed["action_href"] is None
    assert failed["last_success_at"] == empty["last_success_at"] and not failed["restored"]
    [other] = _read(service.db_path, "2026-05")
    assert other["failure_id"] is None and other["reason"] != "invalid_transaction"
    service.sync_clock = lambda: NOW + 60
    pages.append(_page("restored", row(transaction_id="private-canary")))
    service.sync(connection)
    [restored] = _read(service.db_path)
    assert restored["restored"] and restored["failure_id"] == failed["failure_id"]
    assert restored["retry_at"] is None and restored["last_success_at"] == "2026-07-01T12:01:00Z"
    assert restored["observed_from"] == restored["observed_through"] == "2026-06-12"
    assert not restored["complete"] and restored["action_href"] is None
    assert calls == ["/transactions/sync"] * 4


def test_material_mapping_gap_links_only_the_affected_local_account(banking):
    service, connection, account, pages, _ = banking
    service.sync_clock = lambda: NOW
    with engine.write_tx(service.db_path) as conn:
        other = conn.execute("""INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
            VALUES (?,'private-canary','private-canary','CAD','chequing')""", (connection,)).lastrowid
        conn.execute("""INSERT INTO bank_connections(member_id,item_id,token_ref,consent_version,state)
            VALUES (1,'private-canary','private-canary',?,'active')""", (CONSENT_VERSION,))
    main, unmapped, discovery = _read(service.db_path)
    assert main["account_id"] == account and unmapped["status"] == "mapping_needed"
    assert discovery["status"] == "discovery_pending" and discovery["bank_account_id"] is None
    assert unmapped["action_href"] is discovery["action_href"] is None
    pages[0]["added"] = [row(account_id="private-canary")]
    service.sync(connection)
    main, unmapped, _ = _read(service.db_path)
    assert main["observed_from"] is None and not unmapped["included"]
    assert unmapped["account_id"] is None and unmapped["bank_account_id"] == other
    assert unmapped["action_href"] == f"/connections#account-{connection}-{other}-ledger"
    assert _read(service.db_path, "2026-05")[1]["action_href"] is None
    for revision, included in enumerate((True, False)):
        service.bind(connection, "private-canary", account_id=account, included=included,
                     ownership="shared", role="secondary", expected_revision=revision)
        sources = _read(service.db_path)
        assert all(item["action_href"] is None for item in sources)
        assert [item["role"] for item in sources if item["included"]] == (
            ["primary", "secondary"] if included else ["primary"])


def test_consent_repair_and_staleness_do_not_erase_committed_history(banking):
    service, connection, _, pages, _ = banking
    service.sync_clock = lambda: NOW
    pages[0] = _page("private-canary", row(date="2026-06-01"),
                     row(date="2026-06-30", transaction_id="end"))
    service.sync(connection)
    [span] = _read(service.db_path)
    assert span["status"] == "current" and span["complete"]
    [stale] = _read(service.db_path, "2026-07", NOW + 86400)
    assert stale["status"] == "stale" and not stale["complete"] and stale["action_href"] is None
    service.consent(1, granted=False, version=CONSENT_VERSION)
    [blocked] = _read(service.db_path)
    assert blocked["reason"] == "consent_required" and blocked["action_href"] is None
    service.consent(1, granted=True, version=CONSENT_VERSION)
    service.transport = httpx.MockTransport(lambda req: httpx.Response(400, json={"error_code": "ITEM_LOGIN_REQUIRED"}))
    with pytest.raises(BankingError, match="ITEM_LOGIN_REQUIRED"):
        service.sync(connection)
    [broken] = _read(service.db_path)
    assert broken["reason"] == "needs_repair" and broken["action_href"] is None
    [current] = _read(service.db_path, "2026-07")
    assert current["action_href"] == f"/connections#auto-sync-{connection}-state"
    with engine.write_tx(service.db_path) as conn:
        conn.execute("UPDATE bank_connections SET state='active',generation=generation+1 WHERE id=?", (connection,))
    [pending] = _read(service.db_path)
    assert pending["status"] == "awaiting_sync" and pending["action_href"] is None
    for source in (blocked, broken, pending):
        assert not source["complete"] and source["last_success_at"] == span["last_success_at"]


def test_closed_retained_history_prevents_an_unusable_mapping_prompt(banking):
    service, connection, _, pages, _ = banking
    service.sync_clock = lambda: NOW
    with engine.write_tx(service.db_path) as conn:
        conn.execute("""INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
            VALUES (?,'private-canary','private-canary','CAD','chequing')""", (connection,))
        repo_close.mark_closed(conn, "2026-05")
    pages[0]["added"] = [row(account_id="private-canary"),
                         row(account_id="private-canary", transaction_id="hold", pending=True, date="2026-05-01")]
    service.sync(connection)
    _, gap = _read(service.db_path)
    assert gap["status"] == "mapping_needed" and gap["action_href"] is None
    assert gap["reason"] == "closed_history" and gap["observed_from"] == "2026-06-12"


def test_only_current_posted_subjects_support_a_span_and_failure_codes_are_bounded(banking):
    service, connection, _, pages, _ = banking
    service.sync_clock = lambda: NOW
    pages[0] = _page("start", row(date="2026-06-01"), row(date="2026-06-30", transaction_id="end"))
    service.sync(connection)
    pages.append(dict(_page("new"), removed=[{"transaction_id": "end"}]))
    service.sync(connection)
    [partial] = _read(service.db_path)
    assert partial["status"] == "insufficient_history" and partial["observed_through"] == "2026-06-01"
    with engine.write_tx(service.db_path) as conn:
        conn.execute("""INSERT INTO bank_intake_failures(connection_id,generation,reason,subject_hash)
            VALUES (?,2,'private-canary','private-canary')""", (connection,))
        conn.execute("UPDATE bank_connections SET generation=generation+1 WHERE id=?", (connection,))
    [failure] = _read(service.db_path)
    assert failure["reason"] == "window_rejected" and not failure["restored"]
