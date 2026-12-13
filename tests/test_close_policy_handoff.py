"""The named blocker is a read, not a proposal or a preparation step."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_statement_expectations as policies
from app.web.app import create_app
from tests.test_design_close import document, one


@pytest.fixture
def web(monkeypatch, app_env):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    with engine.write_tx(app_env) as conn:
        for account in (1, 2):
            policies.record_policy(conn, account_id=account, effective_from_month="2026-05",
                                   configuration_state="unconfigured", actor="fixture", reason="generated")
    return TestClient(create_app())  # no lifespan, workers or providers


def snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def test_policy_editors_identify_same_name_accounts_before_save(app_env, web):
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE accounts SET name='Everyday', institution='Generated Bank', kind='savings' WHERE id IN (1, 2)")
    fields = {
        'effective_from_month': 'Effective month', 'configuration_state': 'Configuration',
        'requirement_mode': 'Requirement', 'cadence': 'Cadence', 'anchor_month': 'Anchor month',
        'active_from': 'Active from', 'active_to': 'Active to', 'reason': 'Change reason',
    }
    manage = document(web.get('/manage'))
    policies = one(manage, id='statement-policies')
    for account in (1, 2):
        path = f'/manage/accounts/{account}/statement-policy'
        record, = [row for row in policies.find_all('details') if row.find_all('form', action=path)]
        page = document(web.get(path, params={'month': '2026-05'}))
        identity = f'Everyday · Generated Bank · savings · Ledger #{account}'
        assert identity in one(record, 'summary').text and identity in one(page, 'h1').text
        for form in (one(record, 'form', action=path), one(page, 'form', action=path + '?month=2026-05')):
            for name, label in fields.items():
                control = one(form, name=name)
                assert control.attrs['form'] == form.attrs['id']
                assert one(form, 'label', **{'for': control.attrs['id']}).text == label
                accessible = control.attrs['aria-label']
                assert label.lower() in accessible.lower()
                assert accessible.endswith(f' for {identity}')
            save = one(form, 'button', type='submit')
            assert save.text == 'Save policy'
            assert save.attrs['aria-label'] == f'Save policy for {identity}'


def test_account_creation_discloses_currency(web):
    form = one(document(web.get('/manage')), 'form', action='/manage/accounts')
    assert 'Canadian dollars (CAD)' in form.text


def blocker_link(web, month, account):
    close = document(web.get("/close", params={"month": month}))
    article = next(row for row in close.find_all("article") if row.find_all(id=f"policy-account-{account}"))
    link = one(article, "a", href=f"/manage/accounts/{account}/statement-policy?month={month}#policy-review")
    matrix = one(close, id=f"statement-expectation-{account}")
    one(matrix, "a", href=link.attrs["href"])
    return link.attrs["href"]


@pytest.mark.parametrize(("account", "month", "name"), [(1, "2026-05", "Day-to-day checking"),
                                                        (2, "2026-06", "Rainy day savings")])
def test_named_policy_navigation_is_read_only(app_env, web, account, month, name):
    before = snapshot(app_env)
    page = document(web.get(blocker_link(web, month, account)))
    assert name in one(page, "h1", id="policy-review").text
    assert f"Policy for {month}: unconfigured · Effective from 2026-05" in page.text
    form = one(page, "form", method="post")
    assert form.attrs["action"] == f"/manage/accounts/{account}/statement-policy?month={month}"
    assert one(form, "input", name="effective_from_month").attrs.get("value", "") == ""
    assert one(form, "input", name="reason").attrs.get("value", "") == ""
    assert one(form, "button").text == "Save policy"
    one(page, "a", href=f"/close?month={month}#policy-account-{account}")
    assert snapshot(app_env) == before


@pytest.mark.parametrize("query", ["", "?month=2026-06"])
def test_policy_save_respects_runtime_read_only(app_env, web, monkeypatch, query):
    endpoint = f"/manage/accounts/1/statement-policy{query}"
    data = {"effective_from_month": "2026-05", "configuration_state": "configured",
            "requirement_mode": "required", "cadence": "quarterly", "anchor_month": "5",
            "reason": "Generated explicit change for an open month"}
    before = snapshot(app_env)
    with monkeypatch.context() as readonly:
        readonly.setenv("READ_ONLY", "true")
        get_settings.cache_clear()
        # Refuse before acquiring the writer, not merely by rolling it back.
        readonly.setattr(engine, "write_tx", lambda *_: pytest.fail("read-only policy opened a writer"))
        refused = web.post(endpoint, data=data, follow_redirects=False)
        assert refused.status_code == 403
        assert refused.json()["detail"] == "read_only"
    assert snapshot(app_env) == before

    monkeypatch.setenv("READ_ONLY", "false")
    get_settings.cache_clear()
    saved = web.post(endpoint, data=data, follow_redirects=False)
    assert saved.status_code == 303
    assert saved.headers["location"] == ("/close?month=2026-06#policy-account-1" if query else "/manage")
    with engine.read_conn(app_env) as conn:
        policy = policies.policy_for_month(conn, 1, "2026-05")
        assert policy is not None
        assert (policy["cadence"], policy["effective_from_month"], policy["reason"]) == (
            "quarterly", "2026-05", data["reason"],
        )
        audit = conn.execute("SELECT reason FROM statement_expectation_audit "
                             "WHERE policy_id=? AND event_kind='policy_recorded'", (policy["id"],)).fetchall()
        assert [row["reason"] for row in audit] == [data["reason"]]


def test_read_only_policy_views_keep_policy_without_editors(app_env, web, monkeypatch):
    with engine.write_tx(app_env) as conn:
        policies.record_policy(conn, account_id=3, effective_from_month="2026-05",
                               configuration_state="configured", requirement_mode="required",
                               cadence="quarterly", anchor_month=5, active_from="2026-05-08",
                               active_to="2027-05-08", actor="fixture", reason="generated")
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    before = snapshot(app_env)
    scoped = document(web.get(blocker_link(web, "2026-06", 1)))
    assert "Policy for 2026-06: unconfigured" in scoped.text
    one(scoped, "a", href="/close?month=2026-06#policy-account-1")
    assert "Proposed change" not in scoped.text and not scoped.find_all("form", method="post")
    group = one(document(web.get("/manage")), id="statement-policies")
    assert "Day-to-day checking" in group.text and "unconfigured" in group.text
    assert "SYNTHETIC_CARD_9001" in group.text and "configured · required · quarterly" in group.text
    assert "Effective from 2026-05 · anchor month 5 · active from 2026-05-08 · active to 2027-05-08" in group.text
    assert not group.find_all("form") and "Save policy" not in group.text
    assert snapshot(app_env) == before


def test_initial_policy_has_no_household_effective_date(app_env, web, monkeypatch):
    with engine.write_tx(app_env) as conn:
        account = conn.execute(
            "INSERT INTO accounts(name, kind, currency) VALUES ('New savings', 'savings', 'CAD')"
        ).lastrowid
        assert account is not None
        policy = policies.policy_for_month(conn, account, "2026-06")
        assert policy is not None and policy["effective_from_month"] == "0001-01"
    before = snapshot(app_env)
    page = document(web.get(blocker_link(web, "2026-06", account)))
    assert "Policy for 2026-06: unconfigured · No effective date set" in page.text
    assert "0001-01" not in page.text
    assert one(page, "input", name="effective_from_month").attrs["value"] == ""
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    group = one(document(web.get("/manage")), id="statement-policies")
    assert "No effective date set" in group.text and "0001-01" not in group.text
    assert snapshot(app_env) == before


def test_stale_link_shows_applicable_policy_and_returns_to_account(app_env, web):
    link = blocker_link(web, "2026-06", 2)
    with engine.write_tx(app_env) as conn:
        for month, cadence in [("2026-06", "quarterly"), ("2026-07", "annual")]:
            policies.record_policy(conn, account_id=2, effective_from_month=month,
                                   configuration_state="configured", requirement_mode="required",
                                   cadence=cadence, anchor_month=6, actor="fixture", reason="generated")
    before = snapshot(app_env)
    page = document(web.get(link))
    assert "Policy for 2026-06: configured · required · quarterly" in page.text
    assert "no longer" in page.text
    assert not page.find_all("form", method="post")
    dest = one(page, "a", href="/close?month=2026-06#policy-account-2")
    row = one(document(web.get(dest.attrs["href"])), id="statement-expectation-2")
    assert one(row, id="policy-account-2").text == "Rainy day savings"
    assert snapshot(app_env) == before


def test_explicit_save_does_not_change_prepared_month(app_env, web):
    with engine.write_tx(app_env) as conn:
        policies.prepare_period(conn, month="2026-06", actor="fixture", reason="generated")
        before = [tuple(r) for r in conn.execute("SELECT * FROM account_statement_expectations")]
    link = blocker_link(web, "2026-06", 1)
    action = one(document(web.get(link)), "form", method="post").attrs["action"]
    result = web.post(action, data={"effective_from_month": "2026-07", "configuration_state": "configured",
                                   "requirement_mode": "required", "cadence": "monthly", "reason": "generated change"},
                      follow_redirects=False)
    assert result.status_code == 303
    assert result.headers["location"] == "/close?month=2026-06#policy-account-1"
    with engine.read_conn(app_env) as conn:
        added = policies.policy_for_month(conn, 1, "2026-07")
        assert added is not None
        assert (added["effective_from_month"], added["cadence"], added["reason"]) == ("2026-07", "monthly", "generated change")
        assert before == [tuple(r) for r in conn.execute("SELECT * FROM account_statement_expectations")]
        june = policies.policy_for_month(conn, 1, "2026-06")
        assert june is not None and june["configuration_state"] == "unconfigured"
    assert "Policy for 2026-06: unconfigured" in document(web.get(link)).text


def test_prepared_requirement_is_not_replaced_by_a_new_applicable_policy(app_env, web):
    with engine.write_tx(app_env) as conn:
        policies.prepare_period(conn, month="2026-06", actor="fixture", reason="generated")
        policies.record_policy(conn, account_id=1, effective_from_month="2026-06",
                               configuration_state="configured", requirement_mode="required",
                               cadence="monthly", actor="fixture", reason="generated")
    before = snapshot(app_env)
    page = document(web.get(blocker_link(web, "2026-06", 1)))
    assert "Policy for 2026-06: configured · required · monthly · Effective from 2026-06" in page.text
    assert "Prepared requirement for 2026-06: unconfigured" in page.text
    assert one(page, "input", name="effective_from_month").attrs.get("value", "") == ""
    assert snapshot(app_env) == before


@pytest.mark.parametrize(("account", "query"), [("bad", "?month=2026-06"), ("2.0", "?month=2026-06"), (99999, "?month=2026-06"),
    (2**63, "?month=2026-06"), (2, ""), (2, "?month=2026-13"), (2, "?month=0000-06"),
    (2, "?month=2999-06"), (2, "?month=2026-6"), (2, "?month=%202026-06")])
def test_invalid_scope_never_defaults_to_another_policy(app_env, web, account, query):
    before = snapshot(app_env)
    response = web.get(f"/manage/accounts/{account}/statement-policy{query}")
    assert response.status_code in (400, 404, 422)
    assert "Save policy" not in response.text
    assert snapshot(app_env) == before
