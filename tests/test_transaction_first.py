"""Generated Activity journey; accounting remains an independently read authority."""
from __future__ import annotations

import sqlite3

import pytest

from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine


ORIGIN = {"Origin": "http://activity.example.invalid"}
AUTH = {"Authorization": "Bearer generated-activity-test"}
MONTH = "2026-06"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _client(db, monkeypatch, data_dir=None):
    monkeypatch.setenv("DB_PATH", db)
    if data_dir is not None:
        monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("API_TOKEN", AUTH["Authorization"].split()[-1])
    monkeypatch.setenv("PLAID_ORIGIN", ORIGIN["Origin"])
    get_settings.cache_clear()
    from app.web.app import create_app

    return TestClient(create_app(), base_url=ORIGIN["Origin"])


def _account(conn, i, name):
    conn.execute("INSERT INTO accounts(id,name,kind,currency) VALUES (?,?,'credit','CAD')", (i, name))


def _ledger(conn, day, desc, amount, *, account=1, flow="purchase"):
    cur = conn.execute(
        """INSERT INTO transactions(account_id, posted_on, description, amount_cents, source,
                  external_id, flow_kind) VALUES (?,?,?,?, 'manual', ?, ?)""",
        (account, f"{MONTH}-{day}", desc, amount, f"test:{desc}", flow),
    )
    conn.execute("INSERT INTO categories(id,name,kind) VALUES (1,'Uncategorized','expense') ON CONFLICT DO NOTHING")
    conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,1,?)",
                 (cur.lastrowid, amount))
    return f"ledger:{cur.lastrowid}"


def _statement(conn, day, desc, amount, *, account=2, flow="unknown", currency="CAD", pending=0):
    doc = conn.execute("INSERT INTO source_documents(kind,storage_ref) VALUES ('statement',?)",
                       (f"generated:{desc}",)).lastrowid
    cur = conn.execute(
        """INSERT INTO statement_lines(source_document_id,account_id,posted_on,raw_description,amount_cents,
                   row_hash,flow_kind,currency,is_pending) VALUES (?,?,?,?,?,?,?,?,?)""",
        (doc, account, f"{MONTH}-{day}", desc, amount, f"row:{desc}", flow, currency, pending),
    )
    return f"statement:{cur.lastrowid}"


def _summary(client, **params):
    response = client.get("/api/activity", headers=AUTH, params={"month": MONTH, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _command(client, row, action, key, headers=AUTH):
    return client.post("/api/activity/review", headers=headers, json={
        "activity_id": row["activity_id"], "revision": row["revision"], "month": MONTH,
        "expected_event_id": row["review_event_id"], "action": action, "operation_key": key,
    })


def _row(summary, identity):
    return next(row for row in summary["rows"] if row["activity_id"] == identity)


def test_spending_modes_and_exact_reversible_review(empty_db, monkeypatch):
    client = _client(empty_db, monkeypatch)
    with engine.write_tx(empty_db) as conn:
        _account(conn, 1, "Generated ledger card")
        _account(conn, 2, "Generated statement-only card")
        ledger = _ledger(conn, "06", "Generated recognized purchase", -4000)
        staged = _statement(conn, "07", "POS PURCHASE Generated vendor", -2500)
        pending = _statement(conn, "08", "POS PURCHASE Generated pending", -2500, pending=1)
        unknown = _statement(conn, "09", "Generated uncertain", -2500)
        _statement(conn, "10", "CREDIT CARD PAYMENT", -4000, account=1)

    with engine.read_conn(empty_db) as conn:
        before = [tuple(row) for row in conn.execute("SELECT * FROM v_split_detail")]
    response = _summary(client)
    assert response["spending_cents"] == 6500
    assert _row(response, pending)["contribution_cents"] is None
    assert _row(response, unknown)["contribution_cents"] is None
    assert _summary(client, mode="confirmed")["spending_cents"] == 0
    assert _command(client, _row(response, pending), "recognize", "generated:pending-recognition").status_code == 200
    assert _summary(client, mode="confirmed")["rows"] == []
    original_ledger = _row(response, ledger)
    chosen = _command(client, original_ledger, "recognize", "generated:recognize")
    assert chosen.status_code == 200, chosen.text
    assert _command(client, original_ledger, "recognize", "generated:recognize").json() == chosen.json()
    assert _command(client, original_ledger, "wrong", "generated:recognize").status_code == 409
    assert _command(client, original_ledger, "wrong", "generated:stale").status_code == 409
    assert _command(client, original_ledger, "wrong", "generated:anonymous", headers={}).status_code == 401

    confirmed = _summary(client, mode="confirmed", contributors=1)
    assert confirmed["spending_cents"] == 4000
    assert [row["activity_id"] for row in confirmed["rows"]] == [ledger]
    assert {row["activity_id"] for row in _summary(client, contributors=1)["rows"]} == {ledger, staged}
    from datetime import date
    from app.web.routes import dashboard

    class FixtureDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 6, 15)

    monkeypatch.setattr(dashboard, "date", FixtureDate)
    default_home = client.get("/").text
    assert 'data-spending-cents="6500"' in default_home
    assert f'/activity?month={MONTH}&amp;mode=all&amp;contributors=1' in default_home
    assert 'data-spending-cents="6500"' in client.get(f"/?month={MONTH}").text
    assert 'data-spending-cents="4000"' in client.get(f"/?month={MONTH}&mode=confirmed").text
    assert "POS PURCHASE Generated vendor" in client.get("/activity").text
    assert "POS PURCHASE Generated vendor" not in client.get(
        f"/activity?month={MONTH}&mode=confirmed&contributors=1").text

    current_ledger = _row(confirmed, ledger)
    assert _command(client, current_ledger, "flag", "generated:flag").status_code == 200
    assert _summary(client, mode="confirmed")["spending_cents"] == 4000
    current_ledger = _row(_summary(client, triage="flagged"), ledger)
    assert _command(client, current_ledger, "wrong", "generated:wrong").status_code == 200
    assert _summary(client)["spending_cents"] == 2500
    assert _summary(client, mode="confirmed")["spending_cents"] == 0
    current_ledger = _row(_summary(client, triage="wrong"), ledger)
    assert current_ledger["flagged"] and current_ledger["recognized"] and current_ledger["wrong"]
    assert _command(client, current_ledger, "undo_wrong", "generated:undo").status_code == 200
    assert _summary(client, mode="confirmed")["spending_cents"] == 4000
    with engine.read_conn(empty_db) as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM v_split_detail")] == before


def test_actual_csv_import_is_visible_without_reconciliation(empty_db, tmp_path, monkeypatch):
    from tests.test_structured_import_web import _preview

    client = _client(empty_db, monkeypatch, tmp_path / "data")
    client.headers.update(ORIGIN)
    with engine.write_tx(empty_db) as conn:
        _account(conn, 3, "Generated statement-only card")
    raw = (b"date,description,amount,currency,pending,fitid\n"
           b"2026-06-10,POS PURCHASE Generated Coffee,-25.00,CAD,posted,generated-coffee\n"
           b"2026-06-11,CREDIT CARD PAYMENT,-10.00,CAD,posted,generated-payment\n"
           b"2026-06-12,Generated unexplained debit,-5.00,CAD,posted,generated-unknown\n")
    prepared = _preview(client, raw, extra={"closing_balance": "60.00"})
    assert prepared.status_code == 303, prepared.text
    import_id = prepared.headers["location"].rsplit("/", 1)[-1]
    with engine.read_conn(empty_db) as conn:
        revision = conn.execute("SELECT revision FROM structured_statement_imports WHERE id=?", (import_id,)).fetchone()[0]
    staged = client.post(f"/review/import/{import_id}/confirm", data={"expected_revision": revision}, follow_redirects=False)
    assert staged.status_code == 303, staged.text
    with engine.read_conn(empty_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
        assert {tuple(r) for r in conn.execute("SELECT DISTINCT flow_kind,match_status FROM statement_lines")} == {("unknown", "unmatched")}
    summary = _summary(client)
    assert summary["spending_cents"] == 2500
    assert len(summary["rows"]) == 3
    rows = {row["description"]: row for row in summary["rows"]}
    assert rows["POS PURCHASE Generated Coffee"]["contribution_reason"] == "purchase_marker"
    assert rows["CREDIT CARD PAYMENT"]["contribution_cents"] is None
    assert rows["Generated unexplained debit"]["contribution_cents"] is None


from tests.test_banking_feed import banking, row as bank_row  # noqa: E402, F401


@pytest.mark.parametrize("merchant", ["Generated Cafe", "", "pos  purchase Generated\u00a0private    cafe"])
def test_verified_bank_purchase_contributes_once_even_without_merchant_label(banking, monkeypatch, tmp_path, merchant):
    service, connection, account, pages, calls = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    pages[0]["added"] = [bank_row(name="POS PURCHASE Generated private Cafe", merchant_name=merchant)]
    assert service.sync(connection)["observations"] == 1
    paid = _summary(client)
    entry, = paid["rows"]
    assert entry["source_chips"] == ["Ledger", "Plaid"]
    assert entry["description"] == ("Generated Cafe" if merchant == "Generated Cafe" else "Plaid transaction")
    assert entry["contribution_reason"] == "ledger_report"
    assert entry["contribution_cents"] == paid["spending_cents"] == 1234
    with engine.write_tx(service.db_path) as conn:
        unlinked = _statement(conn, "12", "POS PURCHASE Generated private Cafe", -1234, account=account)
    mixed = _summary(client)
    assert len(mixed["rows"]) == 2 and mixed["spending_cents"] == 1234
    assert _row(mixed, entry["activity_id"])["contribution_cents"] == 1234
    assert _row(mixed, unlinked)["contribution_reason"] == "possible_ledger_copy"
    assert calls == ["/transactions/sync"]


# POINT OF SALE is a provisional Activity hint, not an authoritative intake code.
def test_plaid_is_peer_not_prerequisite_or_override(banking, monkeypatch, tmp_path):
    service, connection, account, pages, calls = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    pages[0]["added"] = [
        bank_row(name="POINT OF SALE Generated private ORIGINAL", amount=12.34),
        bank_row(transaction_id="generated-category-only", name="Generated ordinary provider descriptor", amount=8.76,
                 personal_finance_category={"primary": "FOOD_AND_DRINK"}),
        bank_row(transaction_id="generated-pending", name="POS PURCHASE Generated pending descriptor", amount=13,
                 pending=True),
        bank_row(transaction_id="generated-foreign", name="POS PURCHASE Generated foreign descriptor", amount=14,
                 iso_currency_code="USD"),
    ]
    assert service.sync(connection)["observations"] == 4
    assert calls == ["/transactions/sync"]
    response = _summary(client)
    assert calls == ["/transactions/sync"]
    assert response["spending_cents"] == 1234
    assert {row["contribution_reason"] for row in response["rows"]} == {"purchase_marker", "unresolved_flow", "pending", "unsupported_currency"}
    assert "private ORIGINAL" not in str(response)
    assert "generated-txn" not in str(response)
    feed_only = client.get("/activity").text
    assert "private ORIGINAL" not in feed_only
    assert "View Plaid source" in feed_only and 'class="tx-shortcuts"' not in feed_only
    assert all("original_href" not in ref for row in response["rows"] for ref in row["source_refs"])
    plaid = next(row for row in response["rows"] if row["contribution_cents"] == 1234)
    assert plaid["description"] == "Generated Cafe"
    with engine.write_tx(service.db_path) as conn:
        # One exact, still-unlinked statement copy. Keep both rows visible.
        statement = _statement(conn, "12", "POS PURCHASE Generated Cafe", -1234, account=account)
    overlap = _summary(client)
    assert overlap["spending_cents"] == 1234
    assert _row(overlap, statement)["contribution_cents"] == 1234
    assert _row(overlap, plaid["activity_id"])["contribution_reason"] == "possible_statement_copy"
    with engine.write_tx(service.db_path) as conn:
        # Distinct equal charges from one source remain distinct. Two competing
        # statement copies make the cross-source overlap ambiguous.
        another = _statement(conn, "12", "POS PURCHASE Generated Cafe 2", -1234, account=account)
    ambiguous = _summary(client)
    assert {statement, another, plaid["activity_id"]} <= {row["activity_id"] for row in ambiguous["rows"]}
    assert ambiguous["spending_cents"] == 0


def test_only_actual_links_merge_and_exact_match_hint_abstains(banking, monkeypatch, tmp_path):
    service, connection, account, pages, _ = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    pages[0]["added"] = [bank_row(name="POS PURCHASE Generated private descriptor")]
    with engine.write_tx(service.db_path) as conn:
        canonical = _ledger(conn, "12", "Generated Cafe", -1234, account=account)
        _ledger(conn, "13", "Generated same-source purchase A", -990, account=account)
        _ledger(conn, "13", "Generated same-source purchase B", -990, account=account)
    service.sync(connection)
    original = _summary(client)
    assert original["spending_cents"] == 1234 + 2 * 990
    plaid = next(row for row in original["rows"] if row["source_kind"] == "plaid")
    assert plaid["contribution_reason"] == "possible_ledger_copy"
    assert [(hint["kind"], hint["activity_id"]) for hint in plaid["suggestions"]] == [("match", canonical)]
    assert _row(original, canonical)["source_chips"] == ["Ledger"]
    assert _command(client, plaid, "flag", "generated:flag-before-link").status_code == 200
    subject_id = plaid["id"]
    plan = service.review_plan(subject_id)
    result = service.decide(subject_id, fingerprint=plan["fingerprint"], operation_key="generated:actual-link",
                            action="match", transaction_id=int(canonical.split(":")[1]), reason="Generated exact evidence")
    assert result["status"] == "matched"
    confirmed = _summary(client, mode="confirmed", contributors=1)
    assert confirmed["spending_cents"] == 1234
    assert [row["activity_id"] for row in confirmed["rows"]] == [canonical]
    assert _row(confirmed, canonical)["source_chips"] == ["Ledger", "Plaid"]
    prior = _summary(client, triage="flagged")["prior_revision_follow_up"]
    assert [(event["activity_id"], event["current_activity_id"]) for event in prior] == [(plaid["activity_id"], canonical)]
    assert _summary(client)["spending_cents"] == original["spending_cents"]


def test_local_category_suggestion_is_proven_and_conflicts_abstain(banking, monkeypatch, tmp_path):
    from app.db import repo_merchant_knowledge as knowledge

    service, connection, account, pages, _ = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    pages[0]["added"] = [
        bank_row(personal_finance_category={"primary": "FOOD_AND_DRINK"}),
        bank_row(transaction_id="generated-private-marker", merchant_name="", amount=17.89,
                 name="POINT OF SALE Generated Cafe"),
        bank_row(transaction_id="generated-original-only", merchant_name="", amount=42.00,
                 name="Generated unknown movement", original_description="POS PURCHASE GENERATED-ORIGINAL-ONLY"),
    ]
    service.sync(connection)
    unsupported = _summary(client)
    assert unsupported["spending_cents"] == 0
    private_id = next(row["activity_id"] for row in unsupported["rows"] if row["amount_cents"] == -1789)
    original_only_id = next(row["activity_id"] for row in unsupported["rows"] if row["amount_cents"] == -4200)
    assert _row(unsupported, private_id)["description"] == "Plaid transaction"
    with engine.write_tx(service.db_path) as conn:
        assert conn.execute("""SELECT p.original_description FROM bank_observation_private_evidence p
            JOIN bank_observations o ON p.observation_id=o.id
            WHERE o.provider_transaction_id='generated-original-only'""").fetchone()[0] == "POS PURCHASE GENERATED-ORIGINAL-ONLY"
        # Historical canonical evidence is the provenance, not Plaid's category.
        prior = _ledger(conn, "01", "Generated Cafe", -990, account=account)
        prior_id = int(prior.split(":")[1])
        category = conn.execute("INSERT INTO categories(name,kind) VALUES ('Generated meals','expense')").lastrowid
        other = conn.execute("INSERT INTO categories(name,kind) VALUES ('Generated groceries','expense')").lastrowid
        scope = knowledge.scope_for(conn, account_id=account)
        conn.execute("UPDATE transaction_splits SET category_id=? WHERE transaction_id=?", (category, prior_id))
        split_id = conn.execute("SELECT id FROM transaction_splits WHERE transaction_id=?", (prior_id,)).fetchone()[0]
        evidence = knowledge.Evidence(transaction_id=prior_id, transaction_split_id=split_id)
        claim = knowledge.confirm_category(conn, descriptor="Generated Cafe", category_id=category, scope=scope,
            operation_key="generated:category-a", actor="operator:test", reason="Generated confirmed evidence", evidence=evidence)
    rows = _summary(client)["rows"]
    plaid = next(row for row in rows if row["source_kind"] == "plaid" and row["amount_cents"] == -1234)
    assert plaid["contribution_cents"] == 1234
    private = next(row for row in rows if row["activity_id"] == private_id)
    assert private["contribution_cents"] == 1789 and private["description"] == "Plaid transaction"
    assert "POINT OF SALE Generated Cafe" not in str(private)
    original_only = next(row for row in rows if row["activity_id"] == original_only_id)
    assert original_only["contribution_cents"] is None and not original_only["suggestions"]
    assert "GENERATED-ORIGINAL-ONLY" not in str(rows)
    assert "GENERATED-ORIGINAL-ONLY" not in client.get(f"/activity?month={MONTH}").text
    assert len(plaid["suggestions"]) == 1
    hint = plaid["suggestions"][0]
    assert hint["category_id"] == category and hint["claim_ids"] == [claim]
    assert not plaid["confirmed"]
    with engine.write_tx(service.db_path) as conn:
        neighbor = _statement(conn, "13", "POS PURCHASE Generated Cafe", -1789, account=account)
    overlap = _summary(client)
    assert overlap["spending_cents"] == 2224  # 9.90 and 12.34; both ambiguous offset copies held.
    assert _row(overlap, private_id)["contribution_reason"] == "ambiguous_overlap"
    assert _row(overlap, neighbor)["contribution_reason"] == "ambiguous_overlap"
    with engine.write_tx(service.db_path) as conn:
        alternative = _ledger(conn, "02", "Generated Cafe other visit", -990, account=account)
        alt_id = int(alternative.split(":")[1])
        conn.execute("UPDATE transaction_splits SET category_id=? WHERE transaction_id=?", (other, alt_id))
        alt_split = conn.execute("SELECT id FROM transaction_splits WHERE transaction_id=?", (alt_id,)).fetchone()[0]
        knowledge.confirm_category(conn, descriptor="Generated Cafe", category_id=other, scope=scope,
            operation_key="generated:category-b", actor="operator:test", reason="Generated conflicting evidence",
            evidence=knowledge.Evidence(transaction_id=alt_id, transaction_split_id=alt_split))
    response = _summary(client)
    for identity in (plaid["activity_id"], private_id):
        conflicted = _row(response, identity)
        assert conflicted["contribution_cents"] is None and conflicted["suggestions"] == []


def _review_form(html, action="wrong"):
    import re
    from html import unescape

    forms = re.findall(r'<form class="activity-review-form"[^>]+>(.*?)</form>', html, re.S)
    [form] = [form for form in forms if re.search(r'<button[^>]+value="' + re.escape(action) + '"', form)]
    fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))
    return {key: unescape(value) for key, value in fields.items()} | {"action": action}


def _wrong_form(html):
    return _review_form(html)


def test_review_returns_to_actual_continuation(empty_db, tmp_path, monkeypatch):
    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 2, "Generated statement card")
        last = _statement(conn, "01", "POS PURCHASE Generated oldest vendor", -1800)
        for index in range(50):
            _statement(conn, "12", f"POS PURCHASE Generated vendor {index}", -1800)
    first = _summary(client)
    assert len(first["rows"]) == 50 and first["next_cursor"]
    second = client.get("/transactions", params={"month": MONTH, "cursor": first["next_cursor"]})
    assert second.status_code == 200
    fields = _wrong_form(second.text)
    assert fields["activity_id"] == last
    mutation = client.post("/activity/review", headers=ORIGIN, data=fields, follow_redirects=False)
    assert mutation.status_code == 303 and "cursor=" in mutation.headers["location"]
    result = client.get(mutation.headers["location"])
    assert result.status_code == 200 and f'data-activity-id="{last}"' in result.text
    assert "Undo mark wrong" in result.text


def test_durable_browser_signals_close_and_source_revision(empty_db, tmp_path, monkeypatch):
    from app.db import repo_period_policy

    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 2, "Generated statement card")
        subject = _statement(conn, "12", "POS PURCHASE Generated store", -1800)
    page = client.get(f"/activity?month={MONTH}&contributors=1")
    fields = _wrong_form(page.text)
    assert client.post("/activity/review", data=fields).status_code == 403
    assert client.post("/activity/review", data=fields, headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
    accepted = client.post("/activity/review", data=fields, headers=ORIGIN, follow_redirects=False)
    assert accepted.status_code == 303
    assert accepted.headers["location"].startswith(f"/activity?month={MONTH}#statement-")
    assert "Undo mark wrong" in client.get(accepted.headers["location"]).text
    assert _summary(client)["spending_cents"] == 0
    wrong = _row(_summary(client, triage="wrong"), subject)
    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE statement_lines SET raw_description='POS PURCHASE Generated replacement' WHERE id=?",
                     (int(subject.split(":")[1]),))
    assert _command(client, wrong, "undo_wrong", "generated:stale-evidence").status_code == 409
    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE statement_lines SET raw_description='POS PURCHASE Generated store' WHERE id=?",
                     (int(subject.split(":")[1]),))
    assert _command(client, wrong, "undo_wrong", "generated:stale-after-aba").status_code == 409
    callbacks = _summary(client, triage="wrong")["prior_revision_follow_up"]
    assert [(event["activity_id"], event["revision"]) for event in callbacks] == [(subject, wrong["revision"])]
    changed = _row(_summary(client), subject)
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    assert _command(client, changed, "recognize", "generated:readonly").status_code == 403
    monkeypatch.setenv("READ_ONLY", "false")
    get_settings.cache_clear()
    with engine.write_tx(empty_db) as conn:
        repo_period_policy.close_period(conn, month=MONTH, snapshot={}, exceptions=[], actor="test", reason="generated",
                                        operation_key="generated:close")
        incarnation = conn.execute("SELECT incarnation FROM activity_subject_incarnations WHERE statement_line_id=?",
                                   (int(subject.split(":")[1]),)).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="period policy rejects write to closed period"):
            conn.execute("""INSERT INTO activity_review_events(activity_id,incarnation,revision,month,expected_event_id,
                action,recognized,flagged,wrong,actor,operation_key)
                VALUES (?,?,?,?,0,'recognize',1,0,0,'test','generated:closed-sql')""",
                (subject, incarnation, changed["revision"], MONTH))
    refused = _command(client, changed, "recognize", "generated:closed")
    assert refused.status_code == 409 and "closed" in refused.text
    # An exact prior receipt remains replayable, even if accounting later closes.
    assert client.post("/activity/review", data=fields, headers=ORIGIN, follow_redirects=False).status_code == 303
    with engine.read_conn(empty_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM activity_review_events").fetchone()[0] == 1


@pytest.mark.parametrize("statement_first,edge", [(False, False), (True, False), (False, True), (True, True)])
def test_accepted_source_dates_hold_unlinked_statement_copy(banking, monkeypatch, tmp_path, statement_first, edge):
    service, connection, account, pages, _ = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    ledger_day, feed_day = ("24", "01") if edge else ("07", "12")
    feed_date = f"2026-{'07' if edge else '06'}-{feed_day}"
    pages[0]["added"] = [bank_row(date=feed_date, name="POS PURCHASE Generated Cafe")]
    with engine.write_tx(service.db_path) as conn:
        ledger = _ledger(conn, ledger_day, "Generated exact ledger record", -1234, account=account)

    def stage():
        with engine.write_tx(service.db_path) as conn:
            statement = _statement(conn, feed_day, "POS PURCHASE Generated Cafe", -1234, account=account)
            other = _statement(conn, feed_day, "POS PURCHASE Generated unrelated market", -1234, account=account)
            if edge:
                conn.execute("UPDATE statement_lines SET posted_on=?", (feed_date,))
        return statement, other

    if statement_first:
        statement, other = stage()
    assert service.sync(connection)["observations"] == 1
    subject = service.feed()[0]["id"]
    plan = service.review_plan(subject)
    assert service.decide(subject, fingerprint=plan["fingerprint"], operation_key="generated:offset-link",
        action="match", transaction_id=int(ledger.split(":")[1]), reason="Generated offset purchase")["status"] == "matched"
    if not statement_first:
        statement, other = stage()
    response = client.get("/api/activity", params={"month": feed_date[:7]}, headers=AUTH).json()
    assert response["spending_cents"] == (1234 if edge else 2468)
    assert _row(response, statement)["contribution_reason"] == "possible_ledger_copy"
    assert _row(response, other)["contribution_cents"] == 1234
    assert not any(row["source_kind"] == "plaid" for row in response["rows"])
    if not edge:
        assert _row(response, ledger)["source_chips"] == ["Ledger", "Plaid"]


def test_uncommitted_plaid_revision_cannot_return_after_link_and_revoke(banking, monkeypatch, tmp_path):
    service, connection, account, pages, _ = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    pages[0]["added"] = [bank_row(name="POS PURCHASE Generated Cafe")]
    with engine.write_tx(service.db_path) as conn:
        ledger = _ledger(conn, "07", "Generated ledger purchase", -1234, account=account)
    service.sync(connection)
    displayed = next(row for row in _summary(client)["rows"] if row["source_kind"] == "plaid")
    subject = displayed["id"]
    plan = service.review_plan(subject)
    service.decide(subject, fingerprint=plan["fingerprint"], operation_key="generated:link",
        action="match", transaction_id=int(ledger.split(":")[1]), reason="Generated link")
    plan = service.review_plan(subject)
    service.decide(subject, fingerprint=plan["fingerprint"], operation_key="generated:revoke",
        action="revoke", reason="Generated revocation")
    rejected = _command(client, displayed, "flag", "generated:never-committed")
    assert rejected.status_code == 409, rejected.text
    refreshed = _row(_summary(client), displayed["activity_id"])
    assert refreshed["revision"] != displayed["revision"]
    assert _command(client, refreshed, "flag", "generated:after-reload").status_code == 200


def test_reused_ledger_integer_is_not_live_follow_up_target(empty_db, tmp_path, monkeypatch):
    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 1, "Generated card")
        old = _ledger(conn, "12", "Generated deleted purchase", -2000)
    shown = _row(_summary(client), old)
    assert _command(client, shown, "flag", "generated:flag-deleted").status_code == 200
    with engine.write_tx(empty_db) as conn:
        conn.execute("DELETE FROM transactions WHERE id=?", (shown["id"],))
        replacement = _ledger(conn, "12", "Generated unrelated replacement", -2000)
    assert replacement == old
    triage = _summary(client, triage="flagged")
    assert triage["rows"] == []
    [prior] = triage["prior_revision_follow_up"]
    assert prior["activity_id"] == old and prior["current_activity_id"] is None and prior["source_refs"] == []


def test_no_browser_write_actions_without_trusted_origin(empty_db, tmp_path, monkeypatch):
    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 2, "Generated statement card")
        subject = _statement(conn, "12", "POS PURCHASE Generated store", -1800)
    ready = client.get(f"/activity?month={MONTH}")
    fields = _wrong_form(ready.text)
    monkeypatch.delenv("PLAID_ORIGIN")
    get_settings.cache_clear()
    for path in (f"/activity?month={MONTH}", f"/transactions?month={MONTH}", f"/?month={MONTH}"):
        page = client.get(path)
        assert 'Generated store' in page.text and f'data-activity-id="{subject}"' in page.text
        assert 'action="/activity/review"' not in page.text
        assert 'Activity review is read-only' in page.text
    assert client.post("/activity/review", headers=ORIGIN, data=fields).status_code == 403
    assert _command(client, _row(_summary(client), subject), "flag", "generated:bearer-only").status_code == 200


def test_cancelled_private_filter_stays_post_only_through_mode_and_review(empty_db, tmp_path, monkeypatch, caplog):
    import logging
    from tests.test_activity_views import preview_fields

    caplog.set_level(logging.INFO, logger="uvicorn.error.requests")
    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 2, "Generated statement card")
        subject = _statement(conn, "01", "POS PURCHASE Generated private search term", -1800)
        for index in range(51):
            _statement(conn, "12", f"POS PURCHASE Generated newer vendor {index}", -100)
    private = "Generated private search term"
    assert f'data-activity-id="{subject}"' not in client.get("/activity").text
    prepared = client.post("/activity/save-view", headers=ORIGIN, data={"q": private})
    fields = preview_fields(prepared, "/activity/resume")
    resumed = client.post("/activity/resume", headers=ORIGIN, data=fields)
    assert resumed.status_code == 200 and 'action="/activity/filter" method="post" hx-post="/activity/filter"' in resumed.text
    assert 'hx-get="/transactions"' not in resumed.text
    import re
    assert not re.search(r'(?:href|hx-get|action|formaction)="[^"]*[?&]q=', resumed.text)
    changed = client.post("/activity/resume", headers=ORIGIN, data={**fields, "selection": "confirmed"})
    assert changed.status_code == 200 and "No matching activity" in changed.text
    assert private in changed.text  # privately retained input, not a URL or access log
    wrong = _wrong_form(resumed.text)
    assert wrong["destination"] == "private_resume" and wrong["scope"] == ""
    receipt = client.post("/activity/review", headers=ORIGIN, data=wrong, follow_redirects=True)
    assert receipt.status_code == 200
    assert re.findall(r'data-activity-id="([^"]+)"', receipt.text) == [subject]
    assert "Undo mark wrong" in receipt.text and "Marked wrong" in receipt.text
    assert _row(_summary(client, triage="wrong"), subject)["wrong"]
    undo_fields = _review_form(receipt.text, "undo_wrong")
    undone = client.post("/activity/review", headers=ORIGIN, data=undo_fields, follow_redirects=True)
    assert undone.status_code == 200 and f'data-activity-id="{subject}"' in undone.text
    assert "Undo mark wrong" not in undone.text
    assert _summary(client, triage="wrong")["rows"] == []
    # Replaying the accepted Mark wrong acknowledges that event without reviving
    # stale Undo authority or changing the later accepted Undo.
    replay = client.post("/activity/review", headers=ORIGIN, data=wrong, follow_redirects=True)
    assert replay.status_code == 200 and "Undo mark wrong" not in replay.text
    assert "Activity changed since this review was saved." in replay.text
    assert 'data-kind="success" id="review-receipt"' in receipt.text
    assert 'data-kind="warning" id="review-receipt"' in replay.text
    assert 'fnMotion.success(' not in replay.text
    with engine.read_conn(empty_db) as conn:
        assert [row[0] for row in conn.execute("SELECT action FROM activity_review_events ORDER BY id")] == ["wrong", "undo_wrong"]
    for response in (receipt, undone, replay):
        assert response.headers["cache-control"] == "no-store"
        assert "location" not in response.headers and not response.history
        assert not response.request.url.query
        assert not re.search(r'(?:href|hx-get|action|formaction)="[^"]*[?&]q=', response.text)
    assert private not in caplog.text and "private+search" not in caplog.text


def test_provider_merchant_whitespace_duplicate_stays_private_before_and_after_booking(banking, monkeypatch, tmp_path):
    service, connection, _, pages, _ = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    raw = "POINT OF SALE Generated legacy private"
    pages[0]["added"] = [
        bank_row(name=raw, merchant_name="point  of sale Generated\u00a0legacy    private"),
        bank_row(transaction_id="generated-independent", name="POINT OF SALE Generated private separate descriptor",
                 merchant_name="Generated independent shop", amount=23.45),
    ]
    service.sync(connection)
    rows = _summary(client)["rows"]
    duplicate = next(row for row in rows if row["amount_cents"] == -1234)
    assert duplicate["description"] == "Plaid transaction" and duplicate["contribution_cents"] is None
    assert next(row for row in rows if row["amount_cents"] == -2345)["description"] == "Generated independent shop"
    for row in rows:
        plan = service.review_plan(row["id"])
        assert service.decide(row["id"], fingerprint=plan["fingerprint"], operation_key=f"generated:book:{row['id']}",
                              action="new", flow_kind="purchase", reason="Generated reviewed purchase")["status"] == "booked"
    booked = _summary(client)["rows"]
    assert {row["description"] for row in booked} == {"Plaid transaction", "Generated independent shop"}
    assert all(row["source_kind"] == "ledger" and row["counterparty"] == "" for row in booked)
    assert "legacy private" not in client.get(f"/activity?month={MONTH}").text.casefold()


def test_overlap_uses_bounded_buckets_for_dense_ties():
    from app.db.repo_activity import _overlap

    class MeteredRow(dict):
        reads = 0

        def __getitem__(self, key):
            if key in {"names", "activity_id", "source_kind"}:
                type(self).reads += 1
            return super().__getitem__(key)

    def row(source, id, cents, name="Generated repeated tie"):
        return MeteredRow(source_kind=source, activity_id=f"{source}:{id}", id=id, posted_on=f"{MONTH}-20",
            account_id=1, currency="CAD", amount_cents=-cents, contribution_cents=cents,
            contribution_reason="purchase_marker", names={name}, overlap_aliases=[], wrong=False, suggestions=[])

    count = 1000
    ties = [row(source, index, 995) for source in ("plaid", "statement") for index in range(1, count + 1)]
    stmt, plaid = row("statement", 2001, 222), row("plaid", 2001, 222)
    distinct = [row("statement", index, 333) for index in (2002, 2003)]
    _overlap(ties + [stmt, plaid] + distinct, "CAD")
    assert MeteredRow.reads < 16 * len(ties)
    assert all(item["contribution_reason"] == "ambiguous_overlap" and item["contribution_cents"] is None for item in ties)
    assert stmt["contribution_cents"] == 222 and plaid["contribution_reason"] == "possible_statement_copy"
    assert [item["contribution_cents"] for item in distinct] == [333, 333]


def test_match_suggestion_abstains_when_accepted_alias_can_reach_past_month_window(banking, monkeypatch, tmp_path):
    service, connection, account, pages, _ = banking
    client = _client(str(service.db_path), monkeypatch, tmp_path / "data")
    pages[0]["added"] = [bank_row(date="2026-07-07", name="POS PURCHASE Generated Cafe")]
    with engine.write_tx(service.db_path) as conn:
        canonical = _ledger(conn, "30", "Generated Cafe", -1234, account=account)
        candidate = _statement(conn, "30", "POS PURCHASE Generated Cafe", -1234, account=account)
        competitor = _statement(conn, "07", "POS PURCHASE Generated Cafe competitor", -1234, account=account)
        conn.execute("UPDATE statement_lines SET posted_on='2026-07-07',raw_description='POS PURCHASE Generated Cafe' WHERE id=?",
                     (int(competitor.split(":")[1]),))
        _ledger(conn, "30", "Generated unique market", -2999, account=account)
        control = _statement(conn, "30", "POS PURCHASE Generated unique market", -2999, account=account)
    service.sync(connection)
    subject = service.feed()[0]["id"]
    plan = service.review_plan(subject)
    assert service.decide(subject, fingerprint=plan["fingerprint"], operation_key="generated:alias-month-end",
        action="match", transaction_id=int(canonical.split(":")[1]), reason="Generated accepted offset date")["status"] == "matched"
    monthly = _summary(client)
    assert _row(monthly, candidate)["contribution_reason"] == "possible_ledger_copy"
    assert not _row(monthly, candidate)["suggestions"]
    assert _row(monthly, control)["suggestions"][0]["kind"] == "match"
    from app.db import repo_activity
    with engine.read_conn(service.db_path) as conn:
        unfiltered = repo_activity.query(conn, home_currency="CAD")
    assert not _row(unfiltered, candidate)["suggestions"]
    assert _row(unfiltered, competitor)["contribution_reason"] == "possible_ledger_copy"


def test_open_saved_view_keeps_review_private_through_continuation(empty_db, tmp_path, monkeypatch, caplog):
    import logging
    from urllib.parse import unquote_plus
    from tests.test_activity_views import continuation, save

    caplog.set_level(logging.INFO, logger="uvicorn.error.requests")
    client = _client(empty_db, monkeypatch, tmp_path / "data")
    client.headers.update(ORIGIN)
    client.follow_redirects = False
    with engine.write_tx(empty_db) as conn:
        _account(conn, 2, "Generated statement card")
        last = _statement(conn, "01", "POS PURCHASE Generated private store", -1800)
        for index in range(50):
            _statement(conn, "12", f"POS PURCHASE Generated private store {index}", -100)
    q = "gEnErAtEd PrIvAtE sToRe"
    url = save(client, q=q)
    assert q not in unquote_plus(url)
    opened = client.get(url)
    assert opened.status_code == 200
    link = continuation(opened)
    assert link.startswith(url + "?cursor=") and q not in unquote_plus(link)
    page = client.get(link)
    assert page.status_code == 200
    fields = _wrong_form(page.text)
    assert fields["activity_id"] == last
    assert fields["destination"] == "private_resume" and not fields["scope"]
    assert not any(q in value for value in fields.values())
    receipt = client.post("/activity/review", data=fields)
    assert receipt.status_code == 200 and "location" not in receipt.headers and not receipt.request.url.query
    assert q not in unquote_plus(receipt.text) and "Undo mark wrong" in receipt.text
    assert _row(_summary(client, triage="wrong"), last)["wrong"]
    undone = client.post("/activity/review", data=_review_form(receipt.text, "undo_wrong"))
    assert undone.status_code == 200 and "Undo mark wrong" not in undone.text
    assert _summary(client, triage="wrong")["rows"] == []
    assert '"route":"/activity/review"' in caplog.text and q not in unquote_plus(caplog.text)


def test_semantic_review_respects_month_and_rejects_incompatible_selection(empty_db, tmp_path, monkeypatch):
    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 1, "Generated statement card")
        _ledger(conn, "22", "Generated June unresolved", -100, flow="unknown")
        july = _ledger(conn, "23", "Generated July unresolved", -200, flow="unknown")
        conn.execute("UPDATE transactions SET posted_on='2026-07-23' WHERE id=?", (int(july.split(":")[1]),))
    filters = {"month": "2026-07", "semantic_review": "1"}
    for path in ("/activity", "/transactions"):
        scoped = client.get(path, params=filters)
        assert scoped.status_code == 200 and "Generated July unresolved" in scoped.text
        assert "Generated June unresolved" not in scoped.text and 'aria-label="Activity mode"' not in scoped.text
        for incompatible in ({"mode": "confirmed"}, {"contributors": "1"}, {"triage": "wrong"}, {"month": "2026-13"}):
            refused = client.get(path, params=filters | incompatible)
            assert refused.status_code == 400
    scoped = client.get("/activity", params={"month": "2026-07", "mode": "confirmed"})
    assert 'id="filter-semantic-review"' not in scoped.text


def test_statement_match_lifetime_rejects_aba_without_breaking_exact_replay(empty_db, tmp_path, monkeypatch):
    from app.db import repo_statements

    client = _client(empty_db, monkeypatch, tmp_path / "data")
    with engine.write_tx(empty_db) as conn:
        _account(conn, 2, "Generated statement card")
        ledger = _ledger(conn, "12", "Generated ledger copy", -1800, account=2)
        alternate = _ledger(conn, "12", "Generated different ledger copy", -1800, account=2)
        subject = _statement(conn, "12", "POS PURCHASE Generated store", -1800)
    shown = _row(_summary(client), subject)
    assert _command(client, shown, "flag", "generated:flag-before-match").status_code == 200
    stale = _row(_summary(client), subject)
    with engine.write_tx(empty_db) as conn:
        repo_statements.set_match(conn, shown["id"], status="unmatched")
    assert _row(_summary(client), subject)["revision"] == stale["revision"]
    with engine.write_tx(empty_db) as conn:
        first_id, second_id = (int(value.split(":")[1]) for value in (ledger, alternate))
        repo_statements.set_match(conn, shown["id"], status="matched", transaction_id=first_id)
        matched = conn.execute("SELECT revision FROM activity_subject_incarnations WHERE statement_line_id=?", (shown["id"],)).fetchone()[0]
        repo_statements.set_match(conn, shown["id"], status="matched", transaction_id=second_id)
        repo_statements.set_match(conn, shown["id"], status="matched", transaction_id=first_id)
        assert conn.execute("SELECT revision FROM activity_subject_incarnations WHERE statement_line_id=?", (shown["id"],)).fetchone()[0] == matched + 2
        repo_statements.set_match(conn, shown["id"], status="unmatched")
    assert _command(client, stale, "wrong", "generated:uncommitted-before-match").status_code == 409
    assert _command(client, shown, "flag", "generated:flag-before-match").status_code == 200
    refreshed = _row(_summary(client), subject)
    assert refreshed["revision"] != stale["revision"] and not refreshed["flagged"]
    assert _command(client, refreshed, "wrong", "generated:fresh-after-match").status_code == 200
