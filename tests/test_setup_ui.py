"""Follow first-run links as a browser, without an agent or provider configured."""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.web.app import create_app
from app.web.routes.pwa import STATIC_DIR


class SetupLinks(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href", "")
        url = urlsplit(href)
        if url.path == "/setup" and not url.netloc:
            query = parse_qs(url.query)
            if "mode" in query:
                self.links[query["mode"][0]] = href


@pytest.fixture
def browser(empty_db, monkeypatch, tmp_path):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("DB_PATH", empty_db)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STRICT_LOCAL_MODE", "true")
    monkeypatch.setenv("READ_ONLY", "false")
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("API_CLIENT_TOKEN_DIGESTS", raising=False)
    get_settings.cache_clear()
    try:
        yield TestClient(create_app())
    finally:
        get_settings.cache_clear()


def test_choose_setup_from_empty_home_without_granting_access(browser):
    home = browser.get("/?month=2026-06")
    assert home.status_code == 200
    links = SetupLinks(home.text).links
    assert set(links) == {"agent", "manual"}
    assert "clear your filters" not in home.text.lower()
    assert 'href="/upload"' in home.text
    for href in links.values():
        assert parse_qs(urlsplit(href).query)["month"] == ["2026-06"]
    guided = browser.get(links["agent"])
    assert guided.status_code == 200
    assert guided.headers["cache-control"] == "no-store"
    assert "/api/help" in guided.text and "/api/setup" in guided.text
    assert browser.get("/api/help").status_code == 503
    manual = browser.get(links["manual"])
    assert manual.status_code == 200
    # A previous agent visit can leave a copy-only script in the cache-first worker.
    digest = hashlib.sha256((STATIC_DIR / "setup.js").read_bytes()).hexdigest()[:12]
    script = f'/static/setup.js?v={digest}'
    for page in (home, guided, manual):
        assert page.text.count('/static/setup.js') == 1
        assert f'src="{script}"' in page.text
    assert f'"{script}"' in browser.get('/sw.js').text
    assert 'href="/manage?setup_month=2026-06#accounts"' in manual.text
    assert browser.get("/manage").status_code == 200


def test_setup_return_is_only_a_period_and_cannot_change_the_normal_redirect(browser):
    fields = {"name": "Reserve", "kind": "savings"}
    for bad in ("2026-13", "2026-06&other=1", "//example.invalid"):
        assert browser.get("/manage", params={"setup_month": bad}).status_code == 400
        assert browser.post("/manage/accounts", data={**fields, "setup_month": bad}).status_code == 400
    assert "Reserve" not in browser.get("/manage").text
    plain = browser.post("/manage/accounts", data=fields, follow_redirects=False)
    assert plain.status_code == 303 and plain.headers["location"] == "/manage"


def test_manual_and_guided_paths_resume_the_same_household(browser, monkeypatch):
    import secrets

    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("API_TOKEN", token)
    get_settings.cache_clear()
    headers = {"Authorization": f"Bearer {token}"}
    help_doc = browser.get("/api/help", headers=headers).json()
    workflow = help_doc["workflows"]["setup"]
    assert "GET /setup" in workflow["operations"]
    assert "setup_month" in help_doc["workflows"]["manage"]["operations"]["GET /manage"]
    read = workflow["start"].split()[1] + "?month=2026-06"
    assert browser.get(read, headers=headers).json()["home_state"] == "fresh"
    assert browser.post("/connections/data/member", json={"name": "Robin"}, headers=headers).status_code == 200
    assert "Continue household setup" in browser.get("/").text
    manual = browser.get("/setup?mode=manual&month=2026-06")
    assert "1 active member" in manual.text
    assert "1 active account" not in manual.text
    created = browser.post("/manage/accounts", headers=headers, follow_redirects=False,
                           data={"name": "Reserve", "kind": "savings", "setup_month": "2026-06"})
    assert created.status_code == 303 and created.headers["location"] == "/manage?setup_month=2026-06#accounts"
    state = browser.get(read, headers=headers).json()
    assert state["home_state"] == "ready"
    step = state["steps"]["accounts"]
    assert step["href"] == created.headers["location"]
    account, = browser.get(step["readback"], headers=headers).json()["accounts"]
    assert account["name"] == "Reserve" and account["kind"] == "savings"
    edit = f'/manage/accounts/{account["id"]}'
    fields = {"name": "Rainy day", "kind": "savings", "is_active": "1"}
    assert browser.post(edit, data={**fields, "setup_month": "2026-13"}, headers=headers).status_code == 400
    assert browser.get(step["readback"], headers=headers).json()["accounts"] == [account]
    updated = browser.post(edit, data={**fields, "setup_month": "2026-06"}, headers=headers, follow_redirects=False)
    assert updated.status_code == 303 and updated.headers["location"] == step["href"]
    assert browser.get(step["readback"], headers=headers).json()["accounts"] == [{**account, "name": "Rainy day"}]
    destination = state["steps"]["statement_policy"]["href"]
    assert "month=2026-06" in destination
    assert browser.get(destination).status_code == 200
    for mode in ("manual", "agent"):
        page = browser.get(f"/setup?mode={mode}&month=2026-06")
        assert "1 active account" in page.text and destination in page.text
        assert "Robin" not in page.text and "Rainy day" not in page.text and token not in page.text
        assert "API access is off" not in page.text
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    page = browser.get("/setup?mode=manual&month=2026-06")
    assert "This workspace is read-only" in page.text and 'href="/txn/new"' not in page.text
    assert "You can record transactions" not in page.text


def test_home_prompt_does_not_load_every_statement_policy(browser, monkeypatch):
    from app.db import repo_statement_expectations as policies

    assert browser.post("/manage/accounts", data={"name": "Wallet", "kind": "cash"},
                        follow_redirects=False).status_code == 303
    with monkeypatch.context() as patch:
        def unexpected(*args):
            pytest.fail("Home loaded account policies to decide whether to offer setup")

        patch.setattr(policies, "policy_for_month", unexpected)
        page = browser.get("/?month=2025-03")
    assert page.status_code == 200 and not SetupLinks(page.text).links
    assert 'href="/setup?month=2025-03"' in page.text
    assert "No activity this period" in page.text
