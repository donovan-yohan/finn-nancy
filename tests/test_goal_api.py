"""Keyed HTTP and web paths against the same generated loopback ledger."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
from pathlib import Path

import httpx
import pytest

from app.config import Settings, get_settings
from app.db import engine, repo_ledger, repo_period_policy, repo_statements
from tests.test_activity_sources import _document, _linked_pair
from tests.test_design_nancy import Document
from tests.test_goal_preview_browser import _server
from tests.test_goals import (
    _account, _apply_current, _apply_form, _budget, _category, _expense, _insert_goal, _ledger_rows,
    _seed_month, _snapshot,
)

MONTH = "2024-06"
PREVIEW = f"/api/goals/funding/preview?month={MONTH}"
APPLY = "/api/goals/funding/apply"


@pytest.fixture
def http(empty_db, tmp_path, monkeypatch):
    key = secrets.token_urlsafe(32)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("DB_PATH", empty_db)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("API_TOKEN", key)
    monkeypatch.setenv("READ_ONLY", "false")
    get_settings.cache_clear()
    try:
        with _server() as url, httpx.Client(base_url=url, trust_env=False) as client:
            yield client, {"Authorization": f"Bearer {key}"}
    finally:
        get_settings.cache_clear()


def _lock(conn, month):
    repo_period_policy.close_period(conn, month, snapshot={"month": month}, exceptions=[],
                                    actor="test", reason="generated close", operation_key="fixture-close")


def test_keyed_funding_preview_stale_then_apply_empty_pool_and_readback(empty_db, http):
    client, headers = http
    cats = _seed_month(empty_db, MONTH, [("Books", 6500, 1500)])
    with engine.write_tx(empty_db) as conn:
        goal = _insert_goal(conn, start_month=MONTH, monthly_contribution_cents=6000)
    before = _snapshot(empty_db)
    assert client.get(PREVIEW).status_code == 401
    assert client.get(PREVIEW, headers={"Authorization": "Bearer invalid"}).status_code == 401
    preview = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert preview["can_apply"] and preview["available_cents"] == preview["allocated_cents"] == 5000
    assert preview["rows"][0]["allocation"]["sources"] == [
        {"category_id": cats["Books"], "category_name": "Books 2024-06", "cents": 5000}]
    assert preview["fingerprint"] == _apply_form(client.get(f"/goals/close?month={MONTH}"))["preview"]
    body = {"month": MONTH, "fingerprint": preview["fingerprint"]}
    assert client.post(APPLY, json=body).status_code == 401
    assert client.post(APPLY, json={**body, "actual_cents": 9000}, headers=headers).status_code == 422
    assert client.post(APPLY, json={"month": MONTH}, headers=headers).status_code == 422
    for bad in ("2024-13", "9999-12", "", "0000-01"):
        assert client.post(APPLY, json={**body, "month": bad}, headers=headers).status_code == 422
    assert _snapshot(empty_db) == before
    result = client.post(APPLY, json=body, headers=headers).raise_for_status().json()
    assert result == client.get(PREVIEW, headers=headers).json()
    assert not result["can_apply"] and result["rows"][0]["actual_cents"] == 5000
    assert result["rows"][0]["applied_sources"] == preview["rows"][0]["allocation"]["sources"]
    assert client.post(APPLY, json=body, headers=headers).status_code == 409
    with engine.write_tx(empty_db) as conn:
        _budget(conn, cats["Books"], 1500, MONTH)
    before = _snapshot(empty_db)
    assert client.post(APPLY, json={**body, "fingerprint": result["fingerprint"]}, headers=headers).status_code == 409
    empty = client.get(PREVIEW, headers=headers).json()
    assert empty["available_cents"] == 0 and not empty["pool"] and empty["can_apply"]
    row, = empty["rows"]
    assert (row["id"], row["planned_cents"], row["actual_cents"], row["allocation"]["alloc_cents"]) == (goal, 6000, 5000, 0)
    assert _snapshot(empty_db) == before
    result = client.post(APPLY, json={**body, "fingerprint": empty["fingerprint"]}, headers=headers).json()
    assert result == client.get(PREVIEW, headers=headers).json()
    assert not result["can_apply"] and result["rows"][0]["actual_cents"] == 0
    with engine.read_conn(empty_db) as conn:
        assert _ledger_rows(conn, goal) == [(MONTH, 6000, 0)]


@pytest.mark.parametrize("locked", [True, False])
def test_keyed_funding_guards_and_detail_edit_eligibility(empty_db, http, monkeypatch, locked):
    client, headers = http
    _seed_month(empty_db, MONTH, [("Books", 6500, 1500)])
    with engine.write_tx(empty_db) as conn:
        txn = conn.execute("SELECT id FROM transactions").fetchone()[0]
        _insert_goal(conn, start_month="2024-04", target_month="2024-08", linked_transaction_id=txn)
    body = {"month": MONTH, "fingerprint": client.get(PREVIEW, headers=headers).json()["fingerprint"]}
    link = client.get(f"/api/goals?month={MONTH}", headers=headers).json()["goals"][0]["transaction_href"]
    edit = next(a.attrs["href"] for a in Document(client.get(link[4:]).text).root.all("a") if a.text == "Edit transaction")
    pinned = client.get(link, headers=headers).json()["edit_href"]
    assert pinned.startswith(edit + "&txn_pin=")
    if locked:
        with engine.write_tx(empty_db) as conn:
            _lock(conn, MONTH)
    else:
        monkeypatch.setenv("READ_ONLY", "true")
        get_settings.cache_clear()
    before = _snapshot(empty_db)
    assert not client.get(PREVIEW, headers=headers).json()["can_apply"]
    page = client.get(f"/goals/close?month={MONTH}").raise_for_status()
    card, = Document(page.text).root.all("article")
    assert "behind" in card.text and not card.all("form")
    detail = client.get(link, headers=headers).json()
    assert not detail["can_edit"] and detail["edit_href"] is None
    page = client.get(link[4:])
    assert page.status_code == 200 and "Edit transaction" not in page.text
    status = 409 if locked else 403
    assert client.post(APPLY, json=body, headers=headers).status_code == status
    assert client.get(edit).status_code == status
    assert client.post(edit, data={"posted_on": MONTH + "-10", "description": "Changed"}).status_code == status
    assert client.get(pinned, headers=headers).status_code == status
    assert client.post(pinned, data={"posted_on": MONTH + "-10", "description": "Changed"}, headers=headers).status_code == status
    assert _snapshot(empty_db) == before


def _apply(client, headers, preview):
    return client.post(APPLY, json={"month": MONTH, "fingerprint": preview["fingerprint"]}, headers=headers)


def _assert_blocked(db, client, headers, preview):
    before = _snapshot(db)
    assert not preview["can_apply"] and preview["funding_blocker"]
    assert not preview["allocated_cents"] and all(r["allocation"] is None for r in preview["rows"])
    page = client.get(f"/goals/close?month={MONTH}").raise_for_status()
    assert "Funding paused" in page.text and 'name="preview"' not in page.text
    refusal = _apply(client, headers, preview)
    assert refusal.status_code == 409 and refusal.json()["detail"] == preview["funding_blocker"]
    response = client.post("/goals/close", data={"month": MONTH, "preview": preview["fingerprint"]})
    assert response.status_code == 409 and "Nothing applied" in response.text
    assert _snapshot(db) == before


@pytest.mark.parametrize("remaining", [0, 2000])
def test_retained_underspend_before_higher_priority_goal(empty_db, http, remaining):
    client, headers = http
    cats = _seed_month(empty_db, MONTH, [("Books", 9000, 1000), ("Dining", remaining, 0)])
    plan = {"name": "First", "kind": "payoff", "target": "900", "monthly_contribution": "80",
            "start_month": MONTH, "linked_category_id": cats["Books"]}
    assert client.post("/goals", data={**plan, "auto_fund": "1"}).status_code == 303
    first = client.get(PREVIEW, headers=headers).json()
    saved, = _apply(client, headers, first).raise_for_status().json()["rows"]
    assert saved["actual_cents"] == 8000
    assert client.post(f"/goals/{saved['id']}", data=plan).status_code == 303
    assert client.post("/goals", data={**plan, "name": "Next", "priority": "1", "auto_fund": "1"}).status_code == 303
    preview = client.get(PREVIEW, headers=headers).raise_for_status().json()
    new, retained = preview["rows"]
    assert new["name"] == "Next" and new["allocation"]["alloc_cents"] == remaining
    assert retained["allocation"] is None and retained["applied_sources"] == saved["applied_sources"]
    assert preview["reserved_cents"] == 8000 and preview["allocated_cents"] == remaining
    assert new["allocation"]["pool_before_cents"] == remaining
    expected = [{"category_id": cats["Dining"], "category_name": "Dining 2024-06", "cents": 2000}] if remaining else []
    assert new["allocation"]["sources"] == expected
    page = client.get(f"/goals/close?month={MONTH}")
    assert "Reserved for existing goals: $80.00" in page.text
    assert client.post("/goals/close", data=_apply_form(page)).status_code == 303
    result = client.get(PREVIEW, headers=headers).json()
    assert not result["changes"]
    assert [(r["id"], r["actual_cents"], r["applied_sources"]) for r in result["rows"]] == [
        (new["id"], remaining, expected), (saved["id"], 8000, saved["applied_sources"])]


@pytest.mark.parametrize("change", ["depleted", "short", "unknown", "unbalanced"])
def test_retained_underspend_cannot_borrow_or_guess_sources(empty_db, http, change):
    client, headers = http
    cats = _seed_month(empty_db, MONTH, [("Books", 8000, 0), ("Dining", 9000, 0)])
    with engine.write_tx(empty_db) as conn:
        goal = _insert_goal(conn, start_month=MONTH, monthly_contribution_cents=8000, linked_category_id=cats["Books"])
    saved, = _apply(client, headers, client.get(PREVIEW, headers=headers).json()).json()["rows"]
    assert saved["applied_sources"][0]["category_id"] == cats["Books"]
    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE goals SET auto_fund=0 WHERE id=?", (goal,))
        _insert_goal(conn, start_month=MONTH, name="Second")
    stale = client.get(PREVIEW, headers=headers).json()
    assert stale["can_apply"]
    with engine.write_tx(empty_db) as conn:
        if change in ("depleted", "short"):
            _budget(conn, cats["Books"], 0 if change == "depleted" else 7999, MONTH)
        else:
            note = '{"sources":[null]}' if change == "unknown" else (
                '{"sources":[{"category_id":1,"category_name":"Books","cents":1}]}')
            conn.execute("UPDATE goal_ledger SET note=? WHERE goal_id=?", (note, goal))
    before = _snapshot(empty_db)
    assert _apply(client, headers, stale).status_code == 409
    blocked = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert not blocked["can_apply"]
    assert blocked["rows"][0]["actual_cents"] == 8000
    _assert_blocked(empty_db, client, headers, blocked)
    assert _snapshot(empty_db) == before


def test_currency_exclusions_leave_home_and_unspent_categories(empty_db, http, monkeypatch):
    client, headers = http
    monkeypatch.setenv("HOME_CURRENCY", "EUR")
    get_settings.cache_clear()
    cats = _seed_month(empty_db, MONTH, [("Foreign", 4000, 100), ("Mixed", 5000, 200), ("Unspent", 800, 0),
                                         ("Home", 3000, 0), ("Unknown", 1000, 0)])
    with engine.write_tx(empty_db) as conn:
        for name, currency in [("Mixed", "EUR"), ("Home", "EUR"), ("Unknown", "")]:
            account = _account(conn)
            conn.execute("UPDATE accounts SET currency=? WHERE id=?", (currency, account))
            _expense(conn, account_id=account, category_id=cats[name], posted_on=MONTH + "-15",
                     amount_cents=500, external_id=name)
        _insert_goal(conn, start_month=MONTH, linked_category_id=cats["Foreign"])
    preview = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert preview["available_cents"] == preview["allocated_cents"] == 3300
    assert preview["home_currency"] == "EUR" and preview["can_apply"]
    assert {r["category_id"]: r["reason"] for r in preview["excluded_categories"]} == {
        cats["Foreign"]: "non_home_currency", cats["Mixed"]: "mixed_currency", cats["Unknown"]: "unknown_currency"}
    page = client.get(f"/goals/close?month={MONTH}")
    assert "Excluded from funding" in page.text and "Mixed 2024-06" in page.text and "EUR" in page.text
    assert _apply_form(page)["preview"] == preview["fingerprint"]
    applied = _apply(client, headers, preview).raise_for_status().json()
    assert applied == client.get(PREVIEW, headers=headers).json()
    assert [(s["category_id"], s["cents"]) for s in applied["rows"][0]["applied_sources"]] == [
        (cats["Home"], 2500), (cats["Unspent"], 800)]


@pytest.mark.parametrize("home,account,flow", [
    ("CAD", "USD", "purchase"), ("CAD", "", "purchase"), ("", "CAD", "purchase"), ("CAD", "USD", "unknown"),
])
def test_currency_unknown_pool_is_not_a_zero_allocation(empty_db, http, monkeypatch, home, account, flow):
    client, headers = http
    _seed_month(empty_db, MONTH, [("Books", 9000, 1000)])
    with engine.write_tx(empty_db) as conn:
        _insert_goal(conn, start_month=MONTH)
    stale = client.get(PREVIEW, headers=headers).json()
    assert stale["can_apply"] and stale["allocated_cents"] == 8000
    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE accounts SET currency=?", (account,))
        conn.execute("UPDATE transactions SET flow_kind=?", (flow,))
    monkeypatch.setenv("HOME_CURRENCY", home)
    get_settings.cache_clear()
    before = _snapshot(empty_db)
    assert _apply(client, headers, stale).status_code == 409
    blocked = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert blocked["pool"] == [] and blocked["available_cents"] == 0
    _assert_blocked(empty_db, client, headers, blocked)
    assert _snapshot(empty_db) == before


@pytest.mark.parametrize("late_spend", [100, 9000])
def test_currency_change_cannot_erase_applied_goal(empty_db, http, late_spend):
    client, headers = http
    cats = _seed_month(empty_db, MONTH, [("Books", 9000, 1000), ("Other", 500, 0)])
    with engine.write_tx(empty_db) as conn:
        _insert_goal(conn, start_month=MONTH, monthly_contribution_cents=8000)
    applied = _apply(client, headers, client.get(PREVIEW, headers=headers).json()).raise_for_status().json()
    assert applied["rows"][0]["actual_cents"] == 8000
    with engine.write_tx(empty_db) as conn:
        account = _account(conn)
        conn.execute("UPDATE accounts SET currency='USD' WHERE id=?", (account,))
        _expense(conn, account_id=account, category_id=cats["Books"], posted_on=MONTH + "-12",
                 amount_cents=late_spend, external_id="late")
    assert _apply(client, headers, applied).status_code == 409
    blocked = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert not blocked["can_apply"] and blocked["available_cents"] == 500
    assert blocked["rows"][0]["actual_cents"] == 8000
    assert blocked["rows"][0]["applied_sources"] == applied["rows"][0]["applied_sources"]
    _assert_blocked(empty_db, client, headers, blocked)


@pytest.mark.parametrize("currencies,reason", [
    (("EUR",), "non_home_currency"), (("",), "unknown_currency"),
    (("CAD", "EUR"), "mixed_currency"), (("CAD",), None),
])
def test_applied_source_outside_budget_view(empty_db, http, currencies, reason):
    client, headers = http
    original = _seed_month(empty_db, MONTH, [("Books", 10_000, 0)])["Books"]
    with engine.write_tx(empty_db) as conn:
        _insert_goal(conn, start_month=MONTH)
    applied = _apply(client, headers, client.get(PREVIEW, headers=headers).json()).raise_for_status().json()
    saved, = applied["rows"]
    assert saved["actual_cents"] == 10_000
    assert saved["applied_sources"] == [{"category_id": original, "category_name": "Books 2024-06", "cents": 10_000}]
    with engine.write_tx(empty_db) as conn:
        _budget(conn, original, 0, MONTH)
        for i, currency in enumerate(currencies):
            account = _account(conn)
            conn.execute("UPDATE accounts SET currency=? WHERE id=?", (currency, account))
            _expense(conn, account_id=account, category_id=original, posted_on=MONTH + "-12",
                     amount_cents=100, external_id=f"review-{i}", flow_kind="unknown")
        other = _category(conn, "Dining")
        _budget(conn, other, 10_000, MONTH)
        assert conn.execute("SELECT 1 FROM v_budget_vs_actual WHERE month=? AND category_id=?",
                            (MONTH, original)).fetchone() is None
    before = _snapshot(empty_db)
    preview = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert preview["review_needed"] and preview["pool"] == [
        {"category_id": other, "category_name": "Dining", "remaining_cents": 10_000}]
    assert preview["rows"][0]["applied_sources"] == saved["applied_sources"]
    assert _snapshot(empty_db) == before
    if reason:
        assert preview["excluded_categories"] == [
            {"category_id": original, "category_name": "Books 2024-06", "reason": reason}]
        assert preview["distributable_cents"] == 0
        _assert_blocked(empty_db, client, headers, preview)
        assert client.get(PREVIEW, headers=headers).raise_for_status().json() == preview
    else:
        assert preview["can_apply"] and not preview["excluded_categories"]
        replacement = [{"category_id": other, "category_name": "Dining", "cents": 10_000}]
        assert preview["rows"][0]["allocation"]["sources"] == replacement
        result = _apply(client, headers, preview).raise_for_status().json()
        assert result == client.get(PREVIEW, headers=headers).json()
        assert result["rows"][0]["applied_sources"] == replacement


@pytest.mark.parametrize("via_goal", [True, False])
def test_description_edit_preserves_positive_unknown_expense(empty_db, http, via_goal):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        category = _category(conn, "Books")
        txn = repo_ledger.insert_transaction(conn, account_id=_account(conn), posted_on=MONTH + "-10",
            description="Generated", counterparty="Store", amount_cents=2000, source="goal-test",
            external_id="positive", source_document_id=None, source_confidence=1.0, flow_kind="unknown")
        assert txn is not None
        split = repo_ledger.insert_split(conn, transaction_id=txn, category_id=category, amount_cents=2000)
        goal = _insert_goal(conn, start_month=MONTH, linked_transaction_id=txn)
    link = client.get(f"/api/goals?month={MONTH}", headers=headers).json()["goals"][0]["transaction_href"]
    original = client.get(link, headers=headers).raise_for_status().json()["transaction"]
    assert (original["goal_id"], original["id"], original["flow_kind"], original["amount_cents"]) == (goal, txn, "unknown", 2000)
    assert original["splits"] == [{"id": split, "category_id": category, "category_name": "Books", "amount_cents": 2000}]
    detail = Document(client.get(link[4:]).text).root
    edit = next(a.attrs["href"] for a in detail.all("a") if a.text == "Edit transaction") if via_goal else f"/txn/{txn}/edit"
    form, = Document(client.get(edit).text).root.all("form", action=edit)
    fields = {n.attrs["name"]: n.attrs["value"] for n in form.all("input")}
    fields.update({n.attrs["name"]: n.text for n in form.all("textarea")})
    for select in form.all("select"):
        selected, = [o for o in select.all("option") if "selected" in o.attrs]
        fields[select.attrs["name"]] = selected.attrs["value"]
    assert fields["amount"] == "20.00" and fields["flow_kind"] == "unknown"
    fields["description"] = "Updated description"
    response = client.post(edit, data=fields, headers=headers)
    assert response.status_code == 303 and response.headers["location"] == (link[4:] if via_goal else "/activity")
    assert client.get(link, headers=headers).json()["transaction"] == {**original, "description": fields["description"]}
    assert client.post(edit, data={**fields, "amount": "0"}, headers=headers).status_code == 400
    assert client.get(link, headers=headers).json()["transaction"] == {**original, "description": fields["description"]}


@pytest.mark.parametrize("change", ["amount", "split_category"])
def test_goal_edit_href_rejects_same_lifetime_change(empty_db, http, change):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        books, travel = _category(conn, "Books"), _category(conn, "Travel")
        txn = repo_ledger.insert_transaction(conn, account_id=_account(conn), posted_on="2024-05-10",
            description="Generated credit", counterparty="Store", amount_cents=2000, source="goal-test",
            external_id="credit", source_document_id=None, source_confidence=1.0, flow_kind="unknown")
        assert txn is not None
        split = repo_ledger.insert_split(conn, transaction_id=txn, category_id=books, amount_cents=2000)
        goal = _insert_goal(conn, start_month=MONTH, linked_transaction_id=txn)
    link = client.get(f"/api/goals?month={MONTH}", headers=headers).raise_for_status().json()["goals"][0]["transaction_href"]
    held = client.get(link, headers=headers).raise_for_status().json()["edit_href"]
    finance = f"/api/finance/transactions/{txn}"
    edit = client.get(finance, headers=headers).raise_for_status().json()["edit"]["href"]
    fields = {"posted_on": "2024-05-10", "description": "Generated credit", "counterparty": "Store"}
    amount, category = ("21.37", books) if change == "amount" else ("20.00", travel)
    update = {**fields, "amount": amount, "category_id": category}
    assert client.post(edit, data=update, headers=headers).status_code == 303

    before = _snapshot(empty_db)
    correction = {**fields, "description": "Reviewed credit"}
    stale_get = client.get(held, headers=headers)
    stale_post = client.post(held, data=correction, headers=headers)
    assert (stale_get.status_code, stale_post.status_code) == (409, 409)
    assert _snapshot(empty_db) == before

    fresh = client.get(link, headers=headers).raise_for_status().json()
    current = fresh["transaction"]
    cents = 2137 if change == "amount" else 2000
    assert (fresh["month"], current["goal_id"], current["id"], current["flow_kind"], current["amount_cents"]) == (
        MONTH, goal, txn, "unknown", cents)
    assert [(s["id"], s["category_id"], s["amount_cents"]) for s in current["splits"]] == [(split, category, cents)]
    href = fresh["edit_href"]
    form, = Document(client.get(href, headers=headers).raise_for_status().text).root.all("form", action=href)
    assert form.all("input", name="amount", value=amount)
    saved = client.post(href, data=correction, headers=headers)
    assert saved.status_code == 303 and saved.headers["location"] == link.removeprefix("/api")
    assert client.get(link, headers=headers).raise_for_status().json()["transaction"] == {**current, **correction}


def test_goal_originals_distinguish_identical_filenames(empty_db, http):
    client, headers = http
    root = Path(get_settings().data_dir)
    with engine.write_tx(empty_db) as conn:
        txn = _expense(conn, account_id=_account(conn), category_id=_category(conn, "Books"),
                       posted_on="2026-01-05", amount_cents=2012, external_id="same-name")
        _, statement, line = _linked_pair(conn, root, txn)
        second = _document(conn, root, "statement", "Generated linked statement.csv", "Second original")
        conn.execute("UPDATE transactions SET source_document_id=? WHERE id=?", (second, txn))
        repo_statements.set_match(conn, line, status="matched", transaction_id=txn)
        _insert_goal(conn, linked_transaction_id=txn, auto_fund=0)
    link = client.get(f"/api/goals?month={MONTH}", headers=headers).json()["goals"][0]["transaction_href"]
    originals = client.get(link, headers=headers).json()["transaction"]["originals"]
    assert [doc['id'] for doc in originals] == [statement, second]
    main, = Document(client.get(link[4:]).raise_for_status().text).root.all('main')
    for doc in originals:
        anchor, = main.all('a', href=doc['original_href'])
        assert anchor.text == f"Statement: Generated linked statement.csv (#{doc['id']})"


def test_exact_link_originals_explicit_edit_and_stale_relink(empty_db, http):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        account, cat = _account(conn), _category(conn, "Books")
        def purchase(key):
            return _expense(conn, account_id=account, category_id=cat, posted_on="2026-01-05",
                            merchant="Generated shop", amount_cents=2012, external_id=key)
        other, exact = purchase("other"), purchase("exact")
        receipt, statement, line = _linked_pair(conn, Path(get_settings().data_dir), exact)
        repo_statements.set_match(conn, line, status="matched", transaction_id=exact)
        _insert_goal(conn, name="First", linked_transaction_id=other)
        goal = _insert_goal(conn, name="Second", linked_transaction_id=exact, auto_fund=0)
    before = _snapshot(empty_db)
    listing = f"/api/goals?month={MONTH}"
    assert client.get(listing).status_code == 401
    link = client.get(listing, headers=headers).json()["goals"][1]["transaction_href"]
    card, = Document(client.get(f"/goals?month={MONTH}").text).root.all("article", id=f"goal-{goal}")
    href, = [a.attrs["href"] for a in card.all("a") if a.text == "Open linked transaction"]
    assert link == "/api" + href and client.get(link).status_code == 401
    detail = client.get(link, headers=headers).raise_for_status().json()
    txn = detail["transaction"]
    assert detail["month"] == MONTH and detail["can_edit"]
    assert (txn["goal_id"], txn["id"], txn["posted_on"], txn["currency"]) == (goal, exact, "2026-01-05", "CAD")
    assert txn["amount_cents"] == txn["splits"][0]["amount_cents"] == -2012
    assert [doc["id"] for doc in txn["originals"]] == [receipt, statement]
    assert all("storage_ref" not in doc for doc in txn["originals"])
    page = Document(client.get(href).raise_for_status().text).root
    main, = page.all("main")
    assert not main.all("form") and "-$20.12 CAD" in main.text and "Books" in main.text
    assert main.all("a", href=f"/goals?month={MONTH}#goal-{goal}")
    for doc, kind in ((receipt, "receipt"), (statement, "statement")):
        pin, = [item["original_href"] for item in txn["originals"] if item["id"] == doc]
        assert pin.startswith(f"/review/doc/{doc}/file?original=")
        original, = main.all("a", href=pin)
        assert client.get(original.attrs["href"]).text == f"Generated {kind} original"
    edit, = [a.attrs["href"] for a in main.all("a") if a.text == "Edit transaction"]
    finance = client.get(f"/api/finance/transactions/{exact}", headers=headers).raise_for_status().json()
    assert detail["edit_href"] == edit + "&" + finance["edit"]["href"].split("?", 1)[1]
    browser = Document(client.get(edit).raise_for_status().text).root
    assert browser.all("form", action=edit) and browser.all("a", href=href)[0].text == "Cancel"
    editor = Document(client.get(detail["edit_href"], headers=headers).raise_for_status().text).root
    assert editor.all("form", action=detail["edit_href"]) and editor.all("a", href=href)[0].text == "Cancel"
    assert editor.all("a", href=f"/goals?month={MONTH}")
    generic = Document(client.get(f"/txn/{exact}/edit?month={MONTH}").raise_for_status().text).root
    assert generic.all("a", href="/goals") and not generic.all("a", href=f"/goals?month={MONTH}")
    assert _snapshot(empty_db) == before
    data = {"posted_on": txn["posted_on"], "description": "Updated description"}
    assert client.post(detail["edit_href"], data=data, headers=headers).headers["location"] == href
    assert client.get(link, headers=headers).json()["transaction"]["description"] == "Updated description"
    assert "Updated description" in client.get(href).text
    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE goals SET linked_transaction_id=? WHERE id=?", (other, goal))
    before = _snapshot(empty_db)
    assert client.get(link, headers=headers).status_code == 404
    missing = client.get(href)
    assert missing.status_code == 404 and "no longer linked" in missing.text and "Generated shop" not in missing.text
    assert client.post(edit, data=data).status_code == 404
    assert client.post(detail["edit_href"], data=data, headers=headers).status_code == 404
    assert client.post(edit.replace("/edit?", "/delete?")).status_code == 404
    assert _snapshot(empty_db) == before


def test_deleted_and_reused_id_never_substitutes_new_transaction(empty_db, http):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        account, cat = _account(conn), _category(conn, "Generated category")
        old = _expense(conn, account_id=account, category_id=cat, posted_on="2024-06-01", amount_cents=800, external_id="old")
        goal = _insert_goal(conn, linked_transaction_id=old)
    link = client.get(f"/api/goals?month={MONTH}", headers=headers).json()["goals"][0]["transaction_href"]
    with engine.write_tx(empty_db) as conn:
        conn.execute("DELETE FROM transactions WHERE id=?", (old,))
    assert client.get(link, headers=headers).status_code == client.get(link[4:]).status_code == 404
    with engine.write_tx(empty_db) as conn:
        new = _expense(conn, account_id=account, category_id=cat, posted_on="2024-06-01", amount_cents=800, external_id="new")
        assert new == old
        conn.execute("UPDATE goals SET linked_transaction_id=? WHERE id=?", (new, goal))
    assert client.get(link, headers=headers).status_code == client.get(link[4:]).status_code == 404
    current = client.get(f"/api/goals?month={MONTH}", headers=headers).json()["goals"][0]["transaction_href"]
    assert current != link and "No linked originals" in client.get(current[4:]).text


def _definition(**changes):
    return {"name": "Generated trip", "kind": "payoff", "target_cents": 50123, "start_month": MONTH,
            "target_month": None, "monthly_contribution_cents": 1200, "linked_transaction_id": None,
            "linked_incarnation": None, "linked_category_id": None, "auto_fund": False, "priority": 2,
            "brand_owner": "shared", "color": "#ab4567", "notes": "Generated note", **changes}


def test_preview_goal_pace_only_offers_available_replans(http, empty_db):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        history = _insert_goal(conn, start_month="2024-04", target_month="2024-08")
        paused = _insert_goal(conn, start_month="2024-04", target_month="2024-08")
        _apply_current(conn, MONTH)
        conn.execute("UPDATE goals SET auto_fund=0 WHERE id=?", (history,))
        conn.execute("UPDATE goals SET status='paused' WHERE id=?", (paused,))
        _insert_goal(conn, start_month=MONTH, target_month="2024-08")
        zero = _insert_goal(conn, start_month="2024-04", target_month="2024-08", monthly_contribution_cents=0)
    goals = client.get(f"/api/goals?month={MONTH}", headers=headers).raise_for_status().json()["goals"]
    row, = [g for g in goals if g["goal_id"] == zero]
    assert row["payoff"]["state"] == "behind" and row["payoff"]["projected_target_month"] is None
    page = client.get(f"/goals/close?month={MONTH}").raise_for_status()
    cards = Document(page.text).root.all("article")
    assert len(cards) == 4
    path = f"/goals/{zero}/catch-up"
    assert [form.attrs["action"] for card in cards for form in card.all("form")] == [path]
    assert _apply_form(page, path) == row["plan_forms"]["catch-up"]


@pytest.mark.parametrize('action', ['status', 'catch-up', 'extend'])
def test_goal_plan_action_from_help_and_exact_readback(http, action):
    client, headers = http
    guide = client.get('/api/help', headers=headers).raise_for_status().json()['workflows']['goals']
    command = 'POST /goals/{goal_id}/' + action
    saved = client.post('/api/goals', headers=headers, json=_definition(
        start_month='2024-04', target_month='2024-08')).raise_for_status().json()
    goals = client.get(guide['start'].split()[1], params={'month': MONTH}, headers=headers).json()['goals']
    row, = [g for g in goals if g['goal_id'] == saved['goal_id']]
    assert row['status'] == 'active' and row['payoff']['state'] == 'behind'
    assert all(word in guide['operations'][command] for word in ('plan_forms', 'month', 'plan_revision'))
    fields = row['plan_forms'][action]
    assert fields['month'] == MONTH and fields['plan_revision']
    if action == 'status':
        assert fields['status'] == 'paused'
    path = command.split()[1].format(goal_id=row['goal_id'])
    form, = Document(client.get(f'/goals?month={MONTH}').text).root.all('form', action=path)
    assert {n.attrs['name']: n.attrs['value'] for n in form.all('input')} == fields
    assert client.post(path, headers=headers, data=fields).status_code == 303
    result = client.get(row['definition_href'], headers=headers).raise_for_status().json()
    assert result['goal_id'] == saved['goal_id'] and result['revision'] != saved['revision']
    expected = dict(saved['definition'])
    if action == 'catch-up':
        expected['monthly_contribution_cents'] = row['payoff']['required_monthly_cents']
    if action == 'extend':
        expected['target_month'] = row['payoff']['projected_target_month']
    assert result['status'] == fields.get('status', 'active') and result['definition'] == expected


@pytest.mark.parametrize('action', ['catch-up', 'extend', 'cancelled', 'completed'])
def test_unoffered_goal_action_never_changes_on_track_plan(http, empty_db, action):
    client, headers = http
    saved = client.post('/api/goals', headers=headers, json=_definition(target_month='2024-08')).json()
    row, = client.get(f'/api/goals?month={MONTH}', headers=headers).json()['goals']
    assert row['payoff']['state'] == 'on_track'
    prefix = f"/goals/{saved['goal_id']}/"
    page = Document(client.get(f'/goals?month={MONTH}').text).root
    status, = page.all('form', action=prefix + 'status')
    fields = {n.attrs['name']: n.attrs['value'] for n in status.all('input')}
    if action in ('completed', 'cancelled'):
        fields['status'] = action
        path = prefix + 'status'
    else:
        fields.pop('status')
        path = prefix + action
        assert not page.all('form', action=path)
    before = _snapshot(empty_db)
    assert client.post(path, headers=headers, data=fields).status_code == 409
    assert _snapshot(empty_db) == before
    assert set(row['plan_forms']) == {'status'}


@pytest.mark.parametrize('change', ['definition', 'funding', 'month', 'action', 'paused', 'read_only'])
def test_held_goal_plan_form_rechecks_reviewed_state(http, empty_db, monkeypatch, change):
    client, headers = http
    saved = client.post('/api/goals', headers=headers, json=_definition(
        start_month='2024-04', target_month='2024-08')).json()
    goal_id = saved['goal_id']
    prefix = f'/goals/{goal_id}/'
    path = prefix + 'catch-up'
    page = Document(client.get(f'/goals?month={MONTH}').text).root
    form, = page.all('form', action=path)
    fields = {n.attrs['name']: n.attrs['value'] for n in form.all('input')}
    if change == 'definition':
        body = {**saved['definition'], 'notes': 'Later review', 'revision': saved['revision']}
        client.post(f'/api/goals/{goal_id}', headers=headers, json=body).raise_for_status()
    elif change == 'funding':
        with engine.write_tx(empty_db) as conn:
            conn.execute("INSERT INTO goal_ledger(goal_id, month, planned_cents, actual_cents, source, status) "
                         "VALUES (?, '2024-05', 1200, 1000, 'manual', 'applied')", (goal_id,))
    elif change == 'month':
        fields['month'] = '2024-07'
    elif change == 'action':
        path = prefix + 'extend'
    elif change == 'paused':
        pause, = page.all('form', action=prefix + 'status')
        data = {n.attrs['name']: n.attrs['value'] for n in pause.all('input')}
        assert client.post(prefix + 'status', data=data).status_code == 303
    else:
        monkeypatch.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
    before = _snapshot(empty_db)
    for auth in (headers, {}):
        assert client.post(path, data=fields, headers=auth).status_code == (403 if change == 'read_only' else 409)
        assert _snapshot(empty_db) == before
    row, = client.get(f'/api/goals?month={MONTH}', headers=headers).json()['goals']
    if change == 'read_only':
        assert not row['plan_forms']
    elif change == 'paused':
        assert set(row['plan_forms']) == {'status'} and row['plan_forms']['status']['status'] == 'active'
        assert client.post(prefix + 'status', headers=headers, data=row['plan_forms']['status']).status_code == 303
        assert client.get(row['definition_href'], headers=headers).json()['status'] == 'active'


@pytest.mark.parametrize('held_action', ['browser_pause', 'agent_pause', 'catch-up', 'extend', 'edit', 'apply'])
def test_reactivation_does_not_restore_held_goal_authority(http, empty_db, held_action):
    client, headers = http
    _seed_month(empty_db, MONTH, [('Books', 6500, 1500)])
    saved = client.post('/api/goals', headers=headers, json=_definition(
        auto_fund=True, start_month='2024-04', target_month='2024-08')).raise_for_status().json()
    goal_id = saved['goal_id']
    prefix = f'/goals/{goal_id}/'

    def current():
        goal, = client.get(f'/api/goals?month={MONTH}', headers=headers).raise_for_status().json()['goals']
        assert goal['goal_id'] == goal_id
        return goal

    held = current()
    if held_action in ('catch-up', 'extend'):
        pace = _apply_form(client.get(f'/goals/close?month={MONTH}'), prefix + held_action)
        assert pace == held['plan_forms'][held_action]
    preview = client.get(PREVIEW, headers=headers).raise_for_status().json()
    assert preview['can_apply']
    path = prefix + 'status'
    form, = Document(client.get(f'/goals?month={MONTH}').text).root.all('form', action=path)
    browser_pause = {n.attrs['name']: n.attrs['value'] for n in form.all('input')}
    assert client.post(path, headers=headers, data=held['plan_forms']['status']).status_code == 303
    paused = current()
    assert paused['status'] == 'paused'
    assert client.post(path, data=paused['plan_forms']['status']).status_code == 303
    active = current()
    assert active['status'] == 'active' and active['payoff'] == held['payoff']
    before = _snapshot(empty_db)
    if held_action in ('catch-up', 'extend'):
        assert client.post(prefix + held_action, data=pace).status_code == 409
        assert _snapshot(empty_db) == before
    if held_action == 'edit':
        response = client.post(held['definition_href'], headers=headers,
                               json={**saved['definition'], 'name': 'Stale edit', 'revision': saved['revision']})
    elif held_action == 'apply':
        response = client.post(APPLY, headers=headers, json={'month': MONTH, 'fingerprint': preview['fingerprint']})
    elif held_action == 'browser_pause':
        response = client.post(path, data=browser_pause)
    else:
        action = 'status' if held_action == 'agent_pause' else held_action
        response = client.post(prefix + action, headers=headers, data=held['plan_forms'][action])
    assert response.status_code == 409
    assert _snapshot(empty_db) == before and current() == active
    assert client.post(path, headers=headers, data=active['plan_forms']['status']).status_code == 303
    assert current()['status'] == 'paused'


def test_goal_plan_form_rejects_missing_or_ambiguous_review(http, empty_db):
    client, headers = http
    client.post('/api/goals', headers=headers, json=_definition()).raise_for_status()
    row, = client.get(f'/api/goals?month={MONTH}', headers=headers).json()['goals']
    path = f"/goals/{row['goal_id']}/status"
    pause = row['plan_forms']['status']
    before = _snapshot(empty_db)
    assert client.post(path, headers=headers, data={'month': MONTH, 'status': 'paused'}).status_code == 409
    assert client.post(path, headers=headers, data={**pause, 'month': ['2024-05', MONTH]}).status_code == 400
    assert client.post(path + '?status=active', headers=headers, data=pause).status_code == 400
    assert _snapshot(empty_db) == before
    assert client.post(path, headers=headers, data=pause).status_code == 303
    paused = _snapshot(empty_db)
    assert paused != before
    assert client.post(path, headers=headers, data=pause).status_code == 409
    assert _snapshot(empty_db) == paused


def test_goal_controls_follow_payoff_and_status(http, empty_db, tmp_path):
    from tests.test_budget_phone_browser import _browser

    client, headers = http
    with engine.write_tx(empty_db) as conn:
        goal = _insert_goal(conn, name='Generated trip', start_month='2024-04', target_month='2024-08',
                            monthly_contribution_cents=0)
    listing = f'/api/goals?month={MONTH}'
    row, = client.get(listing, headers=headers).json()['goals']
    assert row['payoff']['state'] == 'behind' and row['payoff']['projected_target_month'] is None
    assert set(row['plan_forms']) == {'catch-up', 'status'}
    with _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call('Network.setBypassServiceWorker', bypass=True)
        tab.call('Page.navigate', url=str(client.base_url.join(f'/goals?month={MONTH}')))
        buttons = f"[...document.querySelectorAll('#goal-{goal} form button')].map(b => b.innerText)"
        tab.until(f"{buttons}.includes('Pause')")
        assert tab.evaluate(buttons) == ['Catch up', 'Pause']
        tab.sample('goal-behind-390')
        tab.click(f'''document.querySelector('#goal-{goal} form[action$="/status"] button')''')
        tab.until(f"location.hash === '#goal-{goal}' && {buttons}.includes('Activate')")
        assert tab.evaluate(buttons) == ['Activate']
        tab.sample('goal-paused-390')
    paused, = client.get(listing, headers=headers).json()['goals']
    assert paused['goal_id'] == goal and paused['status'] == 'paused'
    assert set(paused['plan_forms']) == {'status'}


@pytest.mark.parametrize("editing", [False, True], ids=["create", "edit"])
def test_goal_transaction_choice_cannot_follow_reused_id(http, empty_db, editing):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        account, category = _account(conn), _category(conn, "Generated expense")
        args = dict(account_id=account, category_id=category, posted_on="2024-06-01", amount_cents=800)
        old = _expense(conn, external_id="first", **args)
        goal = _insert_goal(conn, start_month=MONTH) if editing else None
    path = f"/goals/{goal}" if editing else "/goals"
    page = path + "/edit" if editing else path
    form = {"name": "Reviewed trip", "kind": "payoff", "target": "501.23", "start_month": MONTH}
    command = _definition()
    if editing:
        revision = client.get("/api" + path, headers=headers).json()["revision"]
        command["revision"] = form["revision"] = revision

    def choices():
        editor, = Document(client.get(page).text).root.all("form", action=path, method="post")
        select, = editor.all("select", name="linked_transaction_id")
        choice, = [opt for opt in select.all("option") if opt.attrs["value"]]
        txn, = client.get("/api/goals/options", headers=headers).json()["transactions"]
        assert txn["id"] == old
        return choice.attrs["value"], txn["incarnation"]

    selected, incarnation = choices()
    with engine.write_tx(empty_db) as conn:
        conn.execute("DELETE FROM transactions WHERE id=?", (old,))
        assert _expense(conn, external_id="second", **args) == old
    before = _snapshot(empty_db)
    stale = {**command, "linked_transaction_id": old, "linked_incarnation": incarnation}
    assert client.post("/api" + path, headers=headers, json=stale).status_code == 409
    refused = client.post(path, headers=headers, data={**form, "linked_transaction_id": selected})
    assert refused.status_code == 409 and "linked transaction changed" in refused.text
    for invalid in (str(old), f"{old}:", f"{old}:invalid", f":{incarnation}"):
        assert client.post(path, headers=headers, data={**form, "linked_transaction_id": invalid}).status_code == 400
    for key in ("linked_transaction_id", "linked_category_id"):
        duplicate = {**form, key: [selected, ""]}
        assert client.post(path, headers=headers, data=duplicate).status_code == 400
    assert _snapshot(empty_db) == before
    fresh, current = choices()
    assert fresh != selected and current != incarnation
    saved = client.post(path, headers=headers, data={**form, "linked_transaction_id": fresh})
    assert saved.status_code == 303
    saved_id = int(saved.headers["location"].split("#goal-")[1])
    assert not editing or saved_id == goal
    definition = client.get(f"/api/goals/{saved_id}", headers=headers).json()["definition"]
    assert definition["linked_transaction_id"] == old and definition["linked_incarnation"] == current


@pytest.mark.parametrize("transport", ["json", "form"])
def test_goal_category_links_require_expense_except_to_keep_current(http, empty_db, transport):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        expense = _category(conn, "Generated expense")
        income, transfer = [conn.execute("INSERT INTO categories(name, kind) VALUES (?, ?)",
                                         (f"Generated {kind}", kind)).lastrowid for kind in ("income", "transfer")]
        goal = _insert_goal(conn, start_month=MONTH, linked_category_id=income, status="paused")
    path = f"/api/goals/{goal}"
    current = client.get(path, headers=headers).raise_for_status().json()
    options = client.get("/api/goals/options", headers=headers).json()["categories"]
    assert expense in {c["id"] for c in options} and not {income, transfer} & {c["id"] for c in options}

    def save(category, *, create=False):
        endpoint = "/api/goals" if create else path
        fields = {} if create else {"revision": current["revision"]}
        if transport == "json":
            body = {**current["definition"], **fields, "linked_category_id": category, "notes": "Reviewed"}
            return client.post(endpoint, headers=headers, json=body)
        form = {"name": "Goal", "kind": "payoff", "target": "1000", "start_month": MONTH, "target_month": "2026-12",
                "monthly_contribution": "100", "auto_fund": "1", "linked_category_id": category or "",
                "notes": "Reviewed", **fields}
        return client.post(endpoint[4:], data=form)

    invalid, accepted = (422, 200) if transport == "json" else (400, 303)
    before = _snapshot(empty_db)
    assert save(income, create=True).status_code == invalid
    assert save(transfer).status_code == invalid
    assert _snapshot(empty_db) == before
    for category in (income, expense, None):
        assert save(category).status_code == accepted
        expected = {**current["definition"], "linked_category_id": category, "notes": "Reviewed"}
        current = client.get(path, headers=headers).raise_for_status().json()
        assert current["definition"] == expected and current["status"] == "paused"
    assert save(income).status_code == invalid
    assert client.get(path, headers=headers).json() == current


def test_legacy_form_omitting_preferred_category_keeps_existing_link(http, empty_db):
    client, headers = http
    with engine.write_tx(empty_db) as conn:
        legacy = conn.execute("INSERT INTO categories(name, kind) VALUES ('Legacy', 'transfer')").lastrowid
        goal = _insert_goal(conn, start_month=MONTH, linked_category_id=legacy)
    form = {"name": "Goal", "kind": "payoff", "target": "1000", "start_month": MONTH, "notes": "Reviewed"}
    assert client.post(f"/goals/{goal}", data=form).status_code == 303
    saved = client.get(f"/api/goals/{goal}", headers=headers).json()["definition"]
    assert saved["notes"] == "Reviewed" and saved["linked_category_id"] == legacy


def test_goal_cli_discovery_duplicate_names_and_exact_form_parity(http, empty_db, tmp_path):
    client, headers = http
    _seed_month(empty_db, MONTH, [("Books", 9000, 1000)])
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR") if k in os.environ}
    env.update(FN_API_URL=str(client.base_url), FN_API_KEY=headers["Authorization"].split()[1])

    def api(method, path, body=None, *, as_form=False):
        args = [str(Path(__file__).resolve().parents[1] / ".venv/bin/fn"), "api", method, path]
        if as_form:
            args.append('--form')
        if body is not None:
            args += ["--data", "-"]
        result = subprocess.run(args, input=json.dumps(body), text=True, capture_output=True,
                                env=env, cwd=tmp_path, timeout=20, check=True)
        response = json.loads(result.stdout)
        assert response["caller"] == "api" and response["status_code"] == (303 if as_form else 200)
        return response["data"]

    workflow = api("GET", "/api/help")["workflows"]["goals"]
    ops = workflow["operations"]
    assert "POST /api/goals" in ops and "revision" in ops["POST /api/goals/{goal_id}"]
    assert "GET /api/goals/{goal_id}" in ops and "GET /api/goals/options" in ops
    assert "edit_href" in ops["GET /api/goals/{goal_id}/transactions/{txn_id}"]
    listing = workflow["start"].split()[1] + f"?month={MONTH}"
    assert not api("GET", listing)["goals"]
    options = api("GET", "/api/goals/options")
    txn, = options["transactions"]
    category, = [c for c in options["categories"] if c["name"] == "Books 2024-06"]
    definition = _definition(linked_transaction_id=txn["id"], linked_incarnation=txn["incarnation"],
                             linked_category_id=category["id"])
    first = api("POST", "/api/goals", definition)
    assert first["definition"] == definition and first["status"] == "active"
    form = {"name": definition["name"], "kind": "payoff", "target": "501.23", "start_month": MONTH,
            "monthly_contribution": "12.00", "linked_category_id": category["id"],
            "linked_transaction_id": f"{txn['id']}:{txn['incarnation']}",
            "auto_fund": "0", "priority": "2", "brand_owner": "shared", "color": "#ab4567", "notes": definition["notes"]}
    created = client.post("/goals", data=form, headers=headers)
    assert created.status_code == 303 and created.headers["x-fn-caller"] == "api"
    second_id = int(created.headers["location"].split("#goal-")[1])
    second = api("GET", f"/api/goals/{second_id}")
    assert second["definition"] == definition and second_id != first["goal_id"]
    third = api("POST", "/api/goals", definition)
    assert len({first["goal_id"], second_id, third["goal_id"]}) == 3
    rows = {row["goal_id"]: row for row in api("GET", listing)["goals"]}
    assert set(rows) == {first["goal_id"], second_id, third["goal_id"]}
    path = rows[second_id]["definition_href"]
    assert path == f"/api/goals/{second_id}" and api("GET", path) == second
    pause = rows[second_id]['plan_forms']['status']
    assert pause['status'] == 'paused' and pause['plan_revision']
    assert client.post(f"/goals/{first['goal_id']}/status", data=pause, headers=headers).status_code == 409
    assert api('GET', rows[first['goal_id']]['definition_href']) == first
    api('POST', f'/goals/{second_id}/status', pause, as_form=True)
    current = api("GET", path)
    assert current["revision"] != second["revision"] and current["status"] == "paused"
    stale = {**definition, "revision": second["revision"], "notes": "Obsolete"}
    assert client.post(path, headers=headers, json=stale).status_code == 409
    assert client.post(f"/goals/{second_id}", data={**form, "revision": second["revision"]}, headers=headers).status_code == 409
    assert client.get(path, headers=headers).json() == current
    change = {**current["definition"], "auto_fund": True, "target_month": "2025-01", "notes": "Reviewed"}
    saved = api("POST", path, {**change, "revision": current["revision"]})
    assert saved == api("GET", path) and saved["definition"] == change and saved["status"] == "paused"
    editor, = Document(client.get(f"/goals/{second_id}/edit").text).root.all("form", action=f"/goals/{second_id}")
    assert editor.all("textarea", name="notes")[0].text == "Reviewed"
    assert "checked" in editor.all("input", name="auto_fund")[0].attrs
    assert editor.all("input", name="target_month")[0].attrs["value"] == "2025-01"
    assert client.post(f"/goals/{second_id}", data=form, headers=headers).status_code == 303
    assert api("GET", path)["definition"] == definition
    for other in (first, third):
        assert api("GET", rows[other["goal_id"]]["definition_href"]) == other
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute("SELECT 1 FROM goal_ledger").fetchall()


@pytest.mark.parametrize("kind", ["payoff", "sinking_fund", "savings_target"])
def test_keyed_form_legacy_omission_and_explicit_choice(http, kind):
    client, headers = http
    form = {"name": "Generated plan", "kind": kind, "target": "19.99", "start_month": MONTH}
    for fields, expected in (({}, kind != "savings_target"), ({"auto_fund": "0"}, False),
                             ({"auto_fund_present": "1"}, False), ({"auto_fund": "1"}, True)):
        saved = client.post("/goals", data={**form, **fields}, headers=headers)
        assert saved.status_code == 303
        goal_id = int(saved.headers["location"].split("#goal-")[1])
        path = f"/api/goals/{goal_id}"
        definition = client.get(path, headers=headers).json()["definition"]
        assert definition["target_cents"] == 1999 and definition["auto_fund"] is expected
    assert client.post(f"/goals/{goal_id}", data=form, headers=headers).status_code == 303
    assert client.get(path, headers=headers).json()["definition"]["auto_fund"] is False


def test_goal_definition_guards_and_failed_edits(http, empty_db, monkeypatch):
    client, headers = http
    _seed_month(empty_db, MONTH, [("Books", 9000, 1000)])
    base = "/api/goals"
    body = _definition()
    created = client.post(base, json=body, headers=headers)
    assert created.status_code == 200 and created.headers["cache-control"] == "no-store"
    goal = created.json()
    path = f"{base}/{goal['goal_id']}"
    edit = {**body, "revision": goal["revision"], "notes": "Private replacement"}
    before = _snapshot(empty_db)
    for endpoint in (base + "/options", path):
        assert client.get(endpoint).status_code == 401
        assert client.get(endpoint, headers=headers).headers["cache-control"] == "no-store"
    for endpoint, command in ((base, body), (path, edit)):
        assert client.post(endpoint, json=command).status_code == 401
        assert client.post(endpoint, data={"name": "wrong transport"}, headers=headers).status_code == 415
        assert client.post(endpoint + "?name=wrong", json=command, headers=headers).status_code == 422
        raw = json.dumps(command)[:-1] + ',"auto_fund":true}'
        assert client.post(endpoint, content=raw, headers={**headers, "Content-Type": "application/json"}).status_code == 422
        for invalid in ({"target_cents": True}, {"target_cents": 0}, {"priority": 2**63}, {"kind": "other"},
                        {"target_month": "2024-05"}, {"start_month": "2024-13"}, {"status": "completed"},
                        {"auto_fund": 1}, {"linked_category_id": 999999}, {"monthly_contribution_cents": -1},
                        {"linked_transaction_id": 999999, "linked_incarnation": "a" * 32}):
            refusal = client.post(endpoint, json={**command, **invalid}, headers=headers)
            assert refusal.status_code == 422 and refusal.headers["cache-control"] == "no-store"
            assert "Private replacement" not in refusal.text
    txn, = client.get(base + "/options", headers=headers).json()["transactions"]
    stale_link = {**edit, "linked_transaction_id": txn["id"], "linked_incarnation": "a" * 32}
    assert client.post(path, json=stale_link, headers=headers).status_code == 409
    assert client.post(path, json=body, headers=headers).status_code == 422
    assert client.post(path, json={**edit, "revision": "0" * 64}, headers=headers).status_code == 409
    assert client.post(base + "/99999", json=edit, headers=headers).status_code == 404
    assert client.get(base + "/99999", headers=headers).status_code == 404
    assert client.get(path, headers=headers).json() == goal
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    assert client.get(path, headers=headers).json() == {**goal, "read_only": True}
    for endpoint, command in ((base, body), (path, edit)):
        refusal = client.post(endpoint, json=command, headers=headers)
        assert refusal.status_code == 403 and refusal.headers["cache-control"] == "no-store"
        assert client.post(endpoint[4:], data={"name": "blocked"}, headers=headers).status_code == 403
    assert _snapshot(empty_db) == before
