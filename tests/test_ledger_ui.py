from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_close
from tests.test_design_nancy import Document
from tests.test_namako_finance import _ledger_snapshot, editor, expense  # noqa: F401 - fixture reuse


def _client():
    from app.web.routes.ledger import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _new(client, **overrides):
    data = {
        "posted_on": "2026-04-01",
        "description": "test txn",
        "counterparty": "",
        "amount": "10.00",
        "account_id": "1",
        "category_id": "4",  # Groceries, expense
        "notes": "",
    }
    data.update(overrides)
    return client.post("/txn/new", data=data, follow_redirects=False)


def test_new_form_renders(app_env):
    r = _client().get("/txn/new")
    assert r.status_code == 200
    body = r.text.lower()
    assert "amount" in body and "account" in body and "category" in body


def test_edit_form_renders(app_env):
    r = _client().get("/txn/3/edit")
    assert r.status_code == 200
    assert "weekly groceries" in r.text.lower()


@pytest.mark.parametrize("keyed", [False, True], ids=["web", "keyed"])
@pytest.mark.parametrize("route", ["/txn/new", "/txn/3/edit"])
def test_read_only_transactions_are_inspection_only(app_env, editor, monkeypatch, keyed, route):
    client, auth = editor
    headers = auth if keyed else {}
    detail = "/api/finance/transactions/3"
    held = client.get(detail, headers=auth).raise_for_status().json()["edit"]["href"]
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    before = _ledger_snapshot(app_env)
    assert client.get(detail, headers=auth).json()["edit"] == {
        "href": None, "fields": [], "blocked_by": "read_only",
    }
    for url in ([route, held] if route.endswith("/edit") else [route]):
        page = client.get(url, headers=headers)
        assert page.status_code == 200
        doc = Document(page.text).root
        main, = doc.all("main")
        assert not [n.tag for n in main.all() if n.tag in {"form", "input", "select", "textarea", "button"}]
        assert "read-only" in main.text.lower() and main.all("a", href="/activity")
        for label in ("Add transaction", "Edit transaction", "Save transaction", "Delete transaction"):
            assert label not in main.text and label not in doc.all("title")[0].text
        if route.endswith("/edit"):
            for value in ("weekly groceries", "2026-01-05", "Synthetic Market", "-$162.43 CAD", "Groceries", "purchase"):
                assert value in main.text
    assert client.get(held + "&txn_pin=stale", headers=headers).status_code == 409
    assert _ledger_snapshot(app_env) == before


def test_read_only_transaction_shows_each_split_and_notes(app_env, editor, expense, monkeypatch):
    client, _ = editor
    txn, *_ = expense
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE transactions SET notes='A & B <check>' WHERE id=?", (txn,))
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    main, = Document(client.get(f"/txn/{txn}/edit").raise_for_status().text).root.all("main")
    assert "A & B <check>" in main.text and "-$12.00 CAD" in main.text
    assert "-$8.00" in main.text and "-$4.00" in main.text
    assert not main.all("form") and "can be changed" not in main.text


@pytest.mark.parametrize("route", ["/activity?month=2026-01", "/transactions?q=weekly", "/?month=2026-01"])
def test_transaction_links_follow_ledger_mode(editor, monkeypatch, route):
    client, _ = editor
    for read_only in (False, True):
        monkeypatch.setenv("READ_ONLY", str(read_only))
        get_settings.cache_clear()
        page = Document(client.get(route).raise_for_status().text).root
        row, = page.all("details", id="transaction-3")
        link, = row.all("a", href="/txn/3/edit")
        assert link.text == ("View transaction" if read_only else "Edit transaction")
        assert row.all("a", href="/chat?why=3")
        if route.startswith("/activity"):
            assert bool(page.all("a", href="/txn/new")) == (not read_only)


def test_delete_form_requires_confirm_naming_txn(app_env):
    # FN-116: the delete transaction form must guard the mutating POST with a
    # confirm step whose copy names the specific transaction being removed.
    r = _client().get("/txn/3/edit")
    assert r.status_code == 200
    assert '/txn/3/delete' in r.text
    assert 'onsubmit=\'return confirm(' in r.text
    assert 'confirm("Delete this transaction? weekly groceries")' in r.text


def test_add_expense(app_env):
    client = _client()
    r = _new(client, description="corner store", amount="12.34", category_id="4")
    assert r.status_code == 303
    assert r.headers["location"] == "/activity"

    with engine.read_conn(app_env) as conn:
        txn = conn.execute(
            "SELECT * FROM transactions WHERE source='manual' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        splits = conn.execute(
            "SELECT * FROM transaction_splits WHERE transaction_id=?", (txn["id"],)
        ).fetchall()

    assert txn["source"] == "manual"
    assert txn["amount_cents"] == -1234
    assert len(splits) == 1
    assert splits[0]["amount_cents"] == -1234
    assert splits[0]["category_id"] == 4


def test_add_income(app_env):
    client = _client()
    r = _new(client, description="side gig", amount="500.00", category_id="1")  # Salary, income
    assert r.status_code == 303

    with engine.read_conn(app_env) as conn:
        txn = conn.execute(
            "SELECT * FROM transactions WHERE source='manual' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert txn["amount_cents"] == 50000


def test_add_transaction_refuses_closed_posted_month(app_env):
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, "2026-04")
    response = _new(
        _client(),
        description="closed month manual",
        flow_kind="purchase",
    )
    assert response.status_code == 409
    assert "2026-04 is closed" in response.text
    with engine.read_conn(app_env) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE description='closed month manual'"
        ).fetchone()[0] == 0


def test_add_refund_keeps_expense_purpose_but_uses_positive_flow_direction(app_env):
    client = _client()
    response = _new(
        client,
        description="grocery refund",
        amount="12.34",
        category_id="4",
        flow_kind="refund",
    )
    assert response.status_code == 303

    with engine.read_conn(app_env) as conn:
        txn = conn.execute(
            "SELECT * FROM transactions WHERE source='manual' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        split = conn.execute(
            "SELECT * FROM transaction_splits WHERE transaction_id=?",
            (txn["id"],),
        ).fetchone()
    assert txn["flow_kind"] == "refund"
    assert txn["amount_cents"] == 1234
    assert split["category_id"] == 4
    assert split["amount_cents"] == 1234


def test_edit_single_split_rewrites_amount_and_category(app_env):
    client = _client()
    # txn id 3: weekly groceries, -16243 cents, category 4 (Groceries)
    r = client.post(
        "/txn/3/edit",
        data={
            "posted_on": "2026-01-05",
            "description": "weekly groceries (updated)",
            "counterparty": "Synthetic Market",
            "notes": "corrected",
            "amount": "99.99",
            "category_id": "5",  # Restaurants, expense
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/activity"

    with engine.read_conn(app_env) as conn:
        txn = conn.execute("SELECT * FROM transactions WHERE id=3").fetchone()
        splits = conn.execute("SELECT * FROM transaction_splits WHERE transaction_id=3").fetchall()

    assert txn["description"] == "weekly groceries (updated)"
    assert txn["amount_cents"] == -9999
    assert len(splits) == 1
    assert splits[0]["amount_cents"] == -9999
    assert splits[0]["category_id"] == 5


def test_browser_signed_edit_then_held_form_read_only(app_env, tmp_path, monkeypatch):
    from app.config import Settings
    from app.db import repo_ledger
    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("READ_ONLY", "false")
    get_settings.cache_clear()
    with engine.write_tx(app_env) as conn:
        txn = repo_ledger.insert_transaction(
            conn, account_id=1, posted_on="2026-06-10", description="Generated credit", counterparty="",
            amount_cents=2000, source="generated", external_id="browser-positive", source_document_id=None,
            source_confidence=1.0, flow_kind="unknown")
        assert txn is not None
        repo_ledger.insert_split(conn, transaction_id=txn, category_id=4, amount_cents=2000)
    with _server() as origin, _browser(tmp_path) as tab:
        tab.call("Network.setBypassServiceWorker", bypass=True)
        url = f"{origin}/txn/{txn}/edit"
        tab.call("Page.navigate", url=url)
        tab.until("document.querySelector('#txn-amount')?.value === '20.00'")
        tab.evaluate("document.querySelector('#txn-amount').select()")
        tab.call("Input.insertText", text="21.00")
        tab.click("document.querySelector('.transaction-form button')")
        tab.until("location.pathname === '/activity'")
        tab.call("Page.navigate", url=url)
        tab.until("document.querySelector('#txn-amount')?.value === '21.00'")
        tab.evaluate("document.querySelector('#txn-description').select()")
        tab.call("Input.insertText", text="Refused")
        monkeypatch.setenv("READ_ONLY", "true")
        get_settings.cache_clear()
        tab.click("document.querySelector('.transaction-form button')")
        tab.until("document.body?.innerText.includes('transactions are read-only')")

        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call("Page.navigate", url=f"{origin}/activity?month=2026-06")
        row = f"#transaction-{txn}"
        tab.click(f"document.querySelector('{row} summary')")
        link = f'''document.querySelector('{row} a[href="/txn/{txn}/edit"]')'''
        assert tab.evaluate(f"{link}.innerText") == "View transaction"
        # Native open precedes the last painted frame of the Activity row.
        tab.evaluate(f"""new Promise(requestAnimationFrame).then(() => Promise.allSettled(
          document.querySelector('{row}').getAnimations().map(a => a.finished))).then(() => true)""")
        tab.click(link)
        tab.until(f"location.href === '{url}' && document.querySelector('main')?.innerText.includes('$21.00 CAD')")
        assert tab.evaluate("document.querySelector('main h2').innerText") == "Generated credit"
        assert not tab.evaluate("!!document.querySelector('main :is(form, input, select, textarea, button)')")
        tab.sample("ledger-read-only-390")
        tab.evaluate("history.back()")
        tab.until(f"location.search === '?month=2026-06' && document.querySelector('{row}')?.open")
    with engine.read_conn(app_env) as conn:
        row = conn.execute(
            "SELECT t.description, t.flow_kind, t.amount_cents, s.amount_cents FROM transactions t "
            "JOIN transaction_splits s ON s.transaction_id=t.id WHERE t.id=?", (txn,)
        ).fetchone()
        assert tuple(row) == ("Generated credit", "unknown", 2100, 2100)


def test_edit_opening_txn_amount_category_rejected(app_env):
    with engine.write_tx(app_env) as conn:
        cat_id = conn.execute(
            "INSERT INTO categories(name, kind, brand_owner, color) "
            "VALUES ('Opening Balance','transfer','shared','#9AA5B1')"
        ).lastrowid
        txn_id = conn.execute(
            "INSERT INTO transactions(account_id, posted_on, description, counterparty, "
            "amount_cents, source, external_id) "
            "VALUES (1, '2026-01-01', 'Opening balance', '', 100000, 'opening', 'open:1')"
        ).lastrowid
        conn.execute(
            "INSERT INTO transaction_splits(transaction_id, category_id, amount_cents) VALUES (?,?,100000)",
            (txn_id, cat_id),
        )

    with engine.read_conn(app_env) as conn:
        before = {r["month"]: r["income_cents"] for r in conn.execute("SELECT * FROM v_cashflow_monthly")}

    client = _client()
    r = client.post(
        f"/txn/{txn_id}/edit",
        data={
            "posted_on": "2026-01-01",
            "description": "Opening balance",
            "counterparty": "",
            "notes": "",
            "amount": "1000.00",
            "category_id": "1",  # Salary, income — would reclassify the opening balance
        },
    )
    assert r.status_code == 400

    with engine.read_conn(app_env) as conn:
        after = {r["month"]: r["income_cents"] for r in conn.execute("SELECT * FROM v_cashflow_monthly")}
        txn = conn.execute("SELECT amount_cents FROM transactions WHERE id=?", (txn_id,)).fetchone()
    assert before == after
    assert txn["amount_cents"] == 100000


def test_dollars_to_cents_half_cent_rounds_up():
    from fastapi import HTTPException

    from app.web.forms import dollars_to_cents

    assert dollars_to_cents("19.995") == 2000
    with pytest.raises(HTTPException) as exc_info:
        dollars_to_cents("abc")
    assert exc_info.value.status_code == 400


def test_add_expense_half_cent_rounds_via_shared_helper(app_env):
    client = _client()
    r = _new(client, description="half cent", amount="19.995", category_id="4")
    assert r.status_code == 303
    with engine.read_conn(app_env) as conn:
        txn = conn.execute(
            "SELECT * FROM transactions WHERE source='manual' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert txn["amount_cents"] == -2000


def test_delete(app_env):
    client = _client()
    r = client.post("/txn/4/delete", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/activity"

    with engine.read_conn(app_env) as conn:
        txn = conn.execute("SELECT * FROM transactions WHERE id=4").fetchone()
        splits = conn.execute("SELECT * FROM transaction_splits WHERE transaction_id=4").fetchall()

    assert txn is None
    assert splits == []


def test_bad_dollars_is_400(app_env):
    client = _client()
    r = _new(client, amount="abc")
    assert r.status_code == 400


def test_unknown_category_is_400_or_404(app_env):
    client = _client()
    r = _new(client, category_id="999")
    assert r.status_code in (400, 404)


def test_unknown_account_is_400_or_404(app_env):
    client = _client()
    r = _new(client, account_id="999")
    assert r.status_code in (400, 404)


def test_two_manual_txns_do_not_collide(app_env):
    client = _client()
    for i in range(2):
        r = _new(client, description=f"manual {i}")
        assert r.status_code == 303

    with engine.read_conn(app_env) as conn:
        rows = conn.execute("SELECT * FROM transactions WHERE source='manual'").fetchall()

    assert len(rows) == 2
    assert len({row["external_id"] for row in rows}) == 2
