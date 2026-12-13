"""Native Home → Goals → Apply on a generated loopback database."""
from __future__ import annotations

import base64
import socket
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from app.config import Settings, get_settings
from app.db import engine, repo_statements
from tests.test_activity_sources import _linked_pair
from tests.test_budget_phone_browser import _browser
from tests.test_goals import (
    _account, _apply_current, _budget, _expense, _insert_goal, _ledger_rows, _seed_month, _snapshot,
)
from tests.test_planning_insight_cards import _insert_category_activity


@contextmanager
def _server(*, ws="none"):
    from app.web.app import create_app

    # Lifespan off: no migrations, workers or external integrations. Socket stays owned.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(create_app(), lifespan="off", access_log=False, log_config=None, ws=ws))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def _tab_to(tab, selector):
    for _ in range(60):
        tab.key("Tab", "Tab", 9)
        if tab.evaluate(f"document.activeElement.matches({selector!r})"):
            return
    pytest.fail(f"Keyboard could not reach {selector}")


@pytest.mark.parametrize("scripts", [False, True], ids=["no-js", "scripts"])
@pytest.mark.parametrize("width,height", [(390, 844), (1440, 1000)])
def test_goal_funding_journey(empty_db, tmp_path, monkeypatch, width, height, scripts):
    month = "2024-06"
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("READ_ONLY", "false")
    monkeypatch.setenv("DB_PATH", empty_db)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    cats = _seed_month(empty_db, month, [("Books", 6500, 1500)])
    with engine.write_tx(empty_db) as conn:
        txn = conn.execute("SELECT id FROM transactions").fetchone()[0]
        receipt, statement, line = _linked_pair(conn, Path(get_settings().data_dir), txn)
        repo_statements.set_match(conn, line, status="matched", transaction_id=txn)
        goal = _insert_goal(conn, name="Weekend trip", start_month="1999-05", monthly_contribution_cents=6000,
                            linked_transaction_id=txn)
    before = _snapshot(empty_db)
    try:
        with _server() as origin, _browser(tmp_path) as tab:
            tab.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=width < 600)
            tab.call("Network.setBypassServiceWorker", bypass=True)
            tab.call("Emulation.setEmulatedMedia", features=[
                {"name": "prefers-color-scheme", "value": "dark" if scripts else "light"},
                {"name": "prefers-reduced-motion", "value": "reduce"},
            ])
            tab.call("Emulation.setScriptExecutionDisabled", value=not scripts)
            tab.call("Page.navigate", url=f"{origin}/?month={month}")
            tab.until("document.querySelector('h1')?.textContent === 'Home'")
            _tab_to(tab, ".fn-more > summary")
            tab.key("Enter", "Enter", 13)
            _tab_to(tab, f'.fn-more a[href="/goals?month={month}"]')
            tab.key("Enter", "Enter", 13)
            tab.until("location.pathname === '/goals' && document.querySelector('#nancy-month')?.value === '2024-06'")
            _tab_to(tab, f'#goal-{goal} a[href^="/goals/{goal}/transactions/{txn}?"]')
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('h1')?.textContent === 'Linked transaction'")
            assert tab.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            assert tab.evaluate("!document.querySelector('main form') && document.querySelector('main').innerText.includes('-$15.00 CAD')")
            assert tab.evaluate("[...document.querySelectorAll('.tx-originals a')].map(a => a.pathname)") == [
                f"/review/doc/{receipt}/file", f"/review/doc/{statement}/file"]
            frame = tab.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
            (tmp_path / f"linked-{width}.png").write_bytes(base64.b64decode(frame["data"]))
            detail = tab.evaluate("location.href")
            assert tab.evaluate("""document.querySelector('.fn-more a[href^="/goals"]').search""") == "?month=2024-06"
            _tab_to(tab, f'main a[href^="/txn/{txn}/edit?"]')
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('#txn-description')?.value === 'Books expense'")
            assert tab.evaluate("""document.querySelector('.fn-more a[href^="/goals"]').search""") == "?month=2024-06"
            _tab_to(tab, '.transaction-form a')
            tab.key("Enter", "Enter", 13)
            tab.until(f"location.href === {detail!r} && !!document.querySelector('.tx-originals')")
            _tab_to(tab, f'main a[href="/goals?month={month}#goal-{goal}"]')
            tab.key("Enter", "Enter", 13)
            tab.until(f"location.hash === '#goal-{goal}' && document.querySelector('#nancy-month')?.value === '2024-06'")
            _tab_to(tab, f'a[href="/goals/close?month={month}"]')
            tab.key("Enter", "Enter", 13)
            tab.until("location.pathname === '/goals/close' && !!document.querySelector('article.goal-card')")
            assert tab.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            assert tab.evaluate("document.querySelector('article').innerText.includes('Books 2024-06 ($50.00)')")
            frame = tab.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
            (tmp_path / f"preview-{width}.png").write_bytes(base64.b64decode(frame["data"]))
            # Native select typeahead, then JS auto-submit or the native fallback.
            _tab_to(tab, "#nancy-month")
            tab.call("Input.dispatchKeyEvent", type="keyDown", key="1", code="Digit1",
                     windowsVirtualKeyCode=49, text="1", unmodifiedText="1")
            tab.call("Input.dispatchKeyEvent", type="keyUp", key="1", code="Digit1", windowsVirtualKeyCode=49)
            if not scripts:
                assert tab.evaluate("document.activeElement.value === '1999-05'")
                _tab_to(tab, ".nancy-period button")
                tab.key("Enter", "Enter", 13)
            tab.until("location.search === '?month=1999-05' && document.querySelector('#nancy-month')?.value === '1999-05'")
            tab.call("Page.navigate", url=f"{origin}/goals/close?month={month}")
            tab.until("location.search === '?month=2024-06' && !!document.querySelector('article.goal-card')")
            _tab_to(tab, 'form[action="/goals/close"][method="post"] button')
            assert tab.evaluate("getComputedStyle(document.activeElement).outlineWidth === '3px'")
            frame = tab.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
            (tmp_path / f"apply-{width}.png").write_bytes(base64.b64decode(frame["data"]))
            assert _snapshot(empty_db) == before
            if scripts:
                with engine.write_tx(empty_db) as conn:
                    _budget(conn, cats["Books"], 1500, month)
                changed = _snapshot(empty_db)
                tab.key("Enter", "Enter", 13)
                tab.until("document.querySelector('main [role=alert]')?.innerText.includes('Nothing applied')")
                assert tab.evaluate("document.querySelector('main').innerText.includes('No category has eligible underspend')")
                assert _snapshot(empty_db) == changed
                _tab_to(tab, 'form[action="/goals/close"][method="post"] button')
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('article')?.innerText.includes('Already applied. No change.')")
            with engine.read_conn(empty_db) as conn:
                assert _ledger_rows(conn, goal) == [(month, 6000, 0 if scripts else 5000)]
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("width,height", [(390, 844), (1440, 1000)])
def test_linked_positive_save_and_retained_funding(empty_db, tmp_path, monkeypatch, width, height):
    month = "2024-06"
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("READ_ONLY", "false")
    monkeypatch.setenv("DB_PATH", empty_db)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    cats = _seed_month(empty_db, month, [("Books", 9000, 1000), ("Dining", 2000, 0), ("Trips", 5000, 100)])
    with engine.write_tx(empty_db) as conn:
        first = _insert_goal(conn, name="Reserve", start_month=month, monthly_contribution_cents=8000,
                             linked_category_id=cats["Books"])
        _apply_current(conn, month)
        conn.execute("UPDATE goals SET auto_fund=0 WHERE id=?", (first,))
        foreign = _account(conn)
        conn.execute("UPDATE accounts SET currency='USD' WHERE id=?", (foreign,))
        _expense(conn, account_id=foreign, category_id=cats["Trips"], posted_on=month + "-16",
                 amount_cents=500, external_id="foreign")
        txn = _insert_category_activity(conn, account_id=_account(conn), category_id=cats["Books"],
            posted_on=month + "-12", merchant="Books", signed_amount_cents=2000,
            external_id="positive", flow_kind="unknown")
        second = _insert_goal(conn, name="Weekend trip", priority=1, start_month=month, linked_transaction_id=txn)

    def capture(name):
        assert tab.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
        frame = tab.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
        (tmp_path / f"{name}-{width}.png").write_bytes(base64.b64decode(frame["data"]))

    try:
        with _server() as origin, _browser(tmp_path) as tab:
            tab.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=width < 600)
            tab.call("Network.setBypassServiceWorker", bypass=True)
            tab.call("Emulation.setEmulatedMedia", features=[
                {"name": "prefers-color-scheme", "value": "light" if width < 600 else "dark"},
                {"name": "prefers-reduced-motion", "value": "reduce"},
            ])
            tab.call("Page.navigate", url=f"{origin}/goals?month={month}")
            tab.until(f"!!document.querySelector('#goal-{second}')")
            _tab_to(tab, f'#goal-{second} a[href^="/goals/{second}/transactions/{txn}?"]')
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('.tx-amount')?.innerText === '$20.00 CAD'")
            _tab_to(tab, f'main a[href^="/txn/{txn}/edit?"]')
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('#txn-description')?.value === 'Books payment'")
            _tab_to(tab, "#txn-description")
            tab.call("Input.insertText", text="Reviewed payment")
            _tab_to(tab, '.transaction-form button[type="submit"]')
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('#transaction-heading')?.innerText === 'Reviewed payment'")
            assert tab.evaluate("document.querySelector('.tx-amount').innerText === '$20.00 CAD'")
            capture("saved")
            _tab_to(tab, f'main a[href="/goals?month={month}#goal-{second}"]')
            tab.key("Enter", "Enter", 13)
            tab.until(f"location.hash === '#goal-{second}' && !!document.querySelector('#nancy-month')")
            _tab_to(tab, f'a[href="/goals/close?month={month}"]')
            tab.key("Enter", "Enter", 13)
            tab.until("location.pathname === '/goals/close' && !!document.querySelector('article')")
            text = tab.evaluate("document.querySelector('main').innerText")
            assert "Trips 2024-06 (mixed currency)" in text
            assert "Reserved for existing goals: $80.00. Left to allocate: $20.00." in text
            assert "From Dining 2024-06 ($20.00)" in text
            capture("reserved")
            _tab_to(tab, 'form[action="/goals/close"][method="post"] button')
            with engine.write_tx(empty_db) as conn:
                _budget(conn, cats["Books"], 1000, month)
            before = _snapshot(empty_db)
            tab.key("Enter", "Enter", 13)
            tab.until("document.querySelector('main [role=alert]')?.innerText.includes('Nothing applied')")
            assert tab.evaluate("document.querySelector('main').innerText.includes('Funding paused')")
            assert tab.evaluate("!document.querySelector('input[name=preview]')")
            capture("blocked")
            assert _snapshot(empty_db) == before
            with engine.read_conn(empty_db) as conn:
                assert _ledger_rows(conn, first) == [(month, 8000, 8000)]
                assert _ledger_rows(conn, second) == []
    finally:
        get_settings.cache_clear()


@pytest.fixture
def goal_editor(empty_db, tmp_path, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("READ_ONLY", "false")
    monkeypatch.setenv("DB_PATH", empty_db)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        with _server() as origin, _browser(tmp_path) as tab:
            tab.call("Network.setBypassServiceWorker", bypass=True)
            tab.call("Emulation.setScriptExecutionDisabled", value=True)
            yield origin, tab
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("action,label,monthly,target", [
    ("catch-up", "Catch up", 20000, "2024-08"),
    ("extend", "Extend", 10000, "2024-11"),
])
def test_preview_goal_pace_replans_without_applying_funding(empty_db, goal_editor, action, label, monthly, target):
    origin, tab = goal_editor
    month = "2024-06"
    with engine.write_tx(empty_db) as conn:
        goal = _insert_goal(conn, start_month="2024-04", target_month="2024-08", target_cents=60000,
                            monthly_contribution_cents=10000)
    tab.call("Page.navigate", url=f"{origin}/goals?month={month}")
    tab.click(f"""document.querySelector('a[href="/goals/close?month={month}"]')""")
    tab.until("location.pathname === '/goals/close' && document.querySelector('#nancy-month')?.value === '2024-06'")
    tab.click("document.querySelector('article .nancy-summary > summary')")
    button = f"""document.querySelector('article details[open] form[action="/goals/{goal}/{action}"] button')"""
    assert tab.evaluate(f"{button}?.innerText") == label
    tab.click(button)
    tab.until("location.pathname !== '/goals/close' && document.readyState === 'complete'")
    assert tab.evaluate("performance.getEntriesByType('navigation')[0].responseStatus") == 200
    assert tab.evaluate("location.href") == f"{origin}/goals?month={month}#goal-{goal}"
    assert tab.evaluate("document.querySelector('#nancy-month').value") == month
    card = tab.evaluate(f"document.querySelector('#goal-{goal}').innerText")
    assert f"${monthly / 100:.2f}/mo" in card and f"target {target}" in card
    with engine.read_conn(empty_db) as conn:
        row = conn.execute("SELECT monthly_contribution_cents, target_month FROM goals WHERE id=?", (goal,)).fetchone()
        assert tuple(row) == (monthly, target)
        assert _ledger_rows(conn, goal) == []


@pytest.mark.parametrize("editing", [False, True], ids=["create", "edit"])
def test_browser_refuses_reused_transaction_choice(empty_db, goal_editor, editing):
    origin, tab = goal_editor
    month = "2024-06"
    category = _seed_month(empty_db, month, [("Books", 9000, 1000)])["Books"]
    with engine.write_tx(empty_db) as conn:
        old, account = conn.execute("SELECT id, account_id FROM transactions").fetchone()
        path = f"/goals/{_insert_goal(conn, start_month=month)}/edit" if editing else "/goals"
    tab.call("Page.navigate", url=f"{origin}{path}?month={month}")
    tab.until("!!document.querySelector('.goal-form')")
    if not editing:
        _tab_to(tab, '.goal-form input[name=name]')
        tab.call("Input.insertText", text="Trip")
    _tab_to(tab, '[name=linked_transaction_id]')
    tab.call("Input.dispatchKeyEvent", type="keyDown", key="#", code="Digit3",
             windowsVirtualKeyCode=51, text="#", unmodifiedText="#")
    tab.call("Input.dispatchKeyEvent", type="keyUp", key="#", code="Digit3", windowsVirtualKeyCode=51)
    assert tab.evaluate("document.activeElement.selectedOptions[0].text").startswith(f"#{old} ")
    if not editing:
        _tab_to(tab, '.goal-form input[name=target]')
        tab.key("Home", "Home", 36)
        tab.call("Input.insertText", text="15")
    _tab_to(tab, '.goal-form button[type=submit]')
    with engine.write_tx(empty_db) as conn:
        conn.execute("DELETE FROM transactions WHERE id=?", (old,))
        assert _expense(conn, account_id=account, category_id=category, posted_on="2024-06-10",
                        amount_cents=1000, external_id="replacement") == old
    before = _snapshot(empty_db)
    tab.key("Enter", "Enter", 13)
    tab.until("document.body?.innerText.includes('linked transaction changed')")
    assert _snapshot(empty_db) == before


def test_goal_edit_keeps_legacy_category_until_explicitly_cleared(empty_db, goal_editor):
    origin, tab = goal_editor
    month = "2024-06"
    _seed_month(empty_db, month, [("Books", 9000, 1000)])
    with engine.write_tx(empty_db) as conn:
        legacy = conn.execute("INSERT INTO categories(name, kind) VALUES ('Old preference', 'income')").lastrowid
        goal = _insert_goal(conn, start_month=month, linked_category_id=legacy, monthly_contribution_cents=8000)
        _apply_current(conn, month)
        assert _ledger_rows(conn, goal) == [(month, 8000, 8000)]
    tab.call("Page.navigate", url=f"{origin}/goals?month={month}")
    select = "document.querySelector('.goal-form [name=linked_category_id]')"
    for expected in (legacy, None):
        tab.until(f"location.pathname === '/goals' && !!{select}")
        assert not tab.evaluate(f"[...{select}.options].some(o => o.value === '{legacy}')")
        _tab_to(tab, f'#goal-{goal} a[href*=edit]')
        tab.key("Enter", "Enter", 13)
        tab.until(f"location.pathname.endsWith('/edit') && !!{select}")
        if expected is None:
            assert tab.evaluate(f"{select}.value") == str(legacy)
            _tab_to(tab, '[name=linked_category_id]')
            tab.call("Input.dispatchKeyEvent", type="keyDown", key="a", code="KeyA",
                     windowsVirtualKeyCode=65, text="a", unmodifiedText="a")
            tab.call("Input.dispatchKeyEvent", type="keyUp", key="a", code="KeyA", windowsVirtualKeyCode=65)
            assert tab.evaluate(f"{select}.value") == ""
        else:
            _tab_to(tab, '.goal-form textarea')
            tab.call("Input.insertText", text="Reviewed")
        _tab_to(tab, '.goal-form button[type=submit]')
        tab.key("Enter", "Enter", 13)
        tab.until(f"location.pathname === '/goals' && location.hash === '#goal-{goal}'")
        with engine.read_conn(empty_db) as conn:
            row = conn.execute("SELECT notes, linked_category_id FROM goals WHERE id=?", (goal,)).fetchone()
            assert tuple(row) == ("Reviewed", expected)
            assert _ledger_rows(conn, goal) == [(month, 8000, 8000)]


@pytest.mark.parametrize("width,height,kind", [(390, 844, "payoff"), (1440, 1000, "sinking_fund")])
def test_review_month_and_explicit_auto_fund_choice(empty_db, tmp_path, monkeypatch, width, height, kind):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("READ_ONLY", "false")
    monkeypatch.setenv("DB_PATH", empty_db)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        with _server() as origin, _browser(tmp_path) as tab:
            tab.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=width < 600)
            tab.call("Network.setBypassServiceWorker", bypass=True)
            tab.call("Page.navigate", url=origin + "/goals/close?month=2024-06")
            tab.until("document.querySelector('h1')?.innerText === 'Preview funding'")
            tab.click("document.querySelector('.fn-more > summary')")
            tab.click("[...document.querySelectorAll('.fn-more a')].find(a => a.innerText === 'Goals')")
            tab.until("location.pathname === '/goals' && !!document.querySelector('.goal-form')")
            assert tab.evaluate("location.search") == "?month=2024-06"
            assert tab.evaluate("document.querySelector('#nancy-month').value") == "2024-06"
            _tab_to(tab, '.goal-form input[name=name]')
            tab.call("Input.insertText", text="Generated trip")
            _tab_to(tab, '.goal-form select[name=kind]')
            if kind == "sinking_fund":
                for key in "si":
                    tab.call("Input.dispatchKeyEvent", type="keyDown", key=key, code="Key" + key.upper(),
                             windowsVirtualKeyCode=ord(key.upper()), text=key, unmodifiedText=key)
                    tab.call("Input.dispatchKeyEvent", type="keyUp", key=key, code="Key" + key.upper(),
                             windowsVirtualKeyCode=ord(key.upper()))
            assert tab.evaluate("document.activeElement.value") == kind
            _tab_to(tab, '.goal-form input[name=target]')
            tab.key("Home", "Home", 36)
            tab.call("Input.insertText", text="15")
            _tab_to(tab, '.goal-form input[type=checkbox]')
            assert tab.evaluate("document.activeElement.checked")
            tab.key(" ", "Space", 32)
            assert not tab.evaluate("document.activeElement.checked")
            _tab_to(tab, '.goal-form button[type=submit]')
            tab.until("""document.activeElement.getBoundingClientRect().bottom <= innerHeight &&
                      document.querySelector('.goal-form input[type=checkbox]').getBoundingClientRect().top >= 0""")
            frame = tab.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
            (tmp_path / f"unchecked-{width}.png").write_bytes(base64.b64decode(frame["data"]))
            tab.key("Enter", "Enter", 13)
            tab.until("!!document.querySelector('article.goal-card')")
            with engine.read_conn(empty_db) as conn:
                goal, = conn.execute("SELECT * FROM goals").fetchall()
                assert goal["kind"] == kind and goal["auto_fund"] == 0 and goal["start_month"] == "2024-06"
            assert tab.evaluate("location.search") == "?month=2024-06"
            tab.click("document.querySelector('article.goal-card a[href*=edit]')")
            tab.until("location.pathname.endsWith('/edit') && !!document.querySelector('.goal-form')")
            assert tab.evaluate("""document.querySelector('.fn-more a[href^="/goals"]').search""") == "?month=2024-06"
            assert tab.evaluate("document.querySelector('.goal-form input[name=target_month]').value") == ""
            assert not tab.evaluate("document.querySelector('.goal-form input[type=checkbox]').checked")
            tab.click("document.querySelector('.goal-form input[type=checkbox]')")
            tab.click("document.querySelector('.goal-form button[type=submit]')")
            tab.until("location.pathname === '/goals' && document.querySelector('#nancy-month')?.value === '2024-06'")
            with engine.read_conn(empty_db) as conn:
                assert conn.execute("SELECT auto_fund FROM goals WHERE id=?", (goal["id"],)).fetchone()[0] == 1
    finally:
        get_settings.cache_clear()
