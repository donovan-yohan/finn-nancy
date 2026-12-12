from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.db import engine, repo_budgets, repo_insight_prose
from tests.test_design_nancy import Document
from tests.test_insight_prose import FakeInsightLLM
from tests.test_planning_insight_cards import _insert_category_activity, _insert_expense


def _client():
    from app.web.app import create_app

    return TestClient(create_app(), base_url="http://localhost", headers={"Origin": "http://localhost"})


def test_budget_page_sets_leisure_budget_and_insights(app_env):
    client = _client()
    with engine.write_tx(app_env) as conn:
        member_id = repo_budgets.create_household_member(conn, name="Generated Budget Owner")

    r = client.post(
        "/categories/5/budget",
        data={"amount": "150.00", "owner_member_id": str(member_id), "is_leisure": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/categories"

    with engine.read_conn(app_env) as conn:
        budget = conn.execute(
            "SELECT * FROM budgets WHERE category_id=5 AND period_month=''"
        ).fetchone()
        category = conn.execute("SELECT is_leisure FROM categories WHERE id=5").fetchone()
        actual = conn.execute(
            """
            SELECT * FROM v_budget_vs_actual
            WHERE month='2026-03' AND category_id=5
            """
        ).fetchone()
        underspend = conn.execute(
            """
            SELECT * FROM v_category_underspend_monthly
            WHERE month='2026-03' AND category_id=5
            """
        ).fetchone()
        leisure = conn.execute(
            "SELECT * FROM v_leisure_vs_bigticket WHERE month='2026-03'"
        ).fetchone()

    assert budget["amount_cents"] == 15000
    assert budget["owner_member_id"] == member_id
    assert category["is_leisure"] == 1
    assert actual["budget_cents"] == 15000
    assert actual["budget_owner"] == "Generated Budget Owner"
    assert actual["actual_cents"] == 6760
    assert actual["remaining_cents"] == 8240
    assert underspend["underspend_cents"] == 8240
    assert leisure["leisure_cents"] == 6760
    assert leisure["bigticket_cents"] == 210000

    page = client.get("/insights?month=2026-03")
    assert page.status_code == 200
    body = page.text
    assert "Restaurants" in body
    assert "$150.00" in body
    assert "$67.60" in body
    assert "$82.40" in body
    assert "Leisure $67.60" in body


def test_budget_members_can_be_added_and_assigned(app_env):
    client = _client()

    r = client.post("/categories/members", data={"name": "Alex"}, follow_redirects=False)
    assert r.status_code == 303

    with engine.read_conn(app_env) as conn:
        alex = conn.execute("SELECT * FROM household_members WHERE name='Alex'").fetchone()
    assert alex is not None

    r2 = client.post(
        "/categories/4/budget",
        data={"amount": "500.00", "owner_member_id": str(alex["id"])},
        follow_redirects=False,
    )
    assert r2.status_code == 303

    with engine.read_conn(app_env) as conn:
        budget = conn.execute(
            "SELECT * FROM budgets WHERE category_id=4 AND period_month=''"
        ).fetchone()
        view_row = conn.execute(
            "SELECT * FROM v_budget_vs_actual WHERE month='2026-03' AND category_id=4"
        ).fetchone()

    assert budget["owner_member_id"] == alex["id"]
    assert view_row["budget_owner"] == "Alex"


def test_big_ticket_threshold_update_changes_classification(app_env):
    client = _client()

    r = client.post(
        "/categories/settings/big-ticket",
        data={"amount": "170.00"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    with engine.read_conn(app_env) as conn:
        setting = conn.execute(
            "SELECT value FROM app_settings WHERE key='big_ticket_threshold_cents'"
        ).fetchone()
        jan = conn.execute(
            "SELECT * FROM v_leisure_vs_bigticket WHERE month='2026-01'"
        ).fetchone()

    assert setting["value"] == "17000"
    # January has only rent at or above the new threshold.
    assert jan["bigticket_cents"] == 210000


@pytest.fixture
def spending(app_env, monkeypatch):
    monkeypatch.setenv("HOME_CURRENCY", "CAD")
    monkeypatch.setenv("API_TOKEN", "generated-insights-test")
    with engine.write_tx(app_env) as conn:
        cad, eur = [
            conn.execute("INSERT INTO accounts(name,kind,currency) VALUES (?, 'credit', ?)",
                         (f"Generated {code}", code)).lastrowid
            for code in ("CAD", "EUR")
        ]
        purpose = conn.execute(
            "INSERT INTO categories(name,kind,brand_owner,color) VALUES ('Other purpose','income','nancy','#aaaaaa')"
        ).lastrowid
        _insert_expense(conn, account_id=cad, category_id=5, posted_on="2026-06-05",
                        merchant="Shared shop", amount_cents=1000, external_id="local")
    return cad, eur, purpose


def test_flow_currency_blocks_mixed_insights_and_summary(app_env, spending):
    from app.workers.insight_prose import build_digest, handle_monthly_insight

    _, eur, purpose = spending
    with engine.write_tx(app_env) as conn:
        repo_insight_prose.upsert(conn, period_month="2026-06", scope="household", kind="monthly_summary",
                                  body="Outdated generated summary", model="generated")
        _insert_expense(conn, account_id=eur, category_id=purpose, posted_on="2026-06-06",
                        merchant="Shared shop", amount_cents=2000, external_id="foreign")
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, "2026-06")
        assert ([m["amount_cents"] for m in ctx["top_merchants"]],
                ctx["leisure"] and ctx["leisure"]["everyday_cents"]) == ([], None)
        assert next(r for r in ctx["budget_rows"] if r["category_id"] == 5)["actual_cents"] == 1000
        assert [t["category_id"] for t in ctx["trends"]] == [5]
        digest = build_digest(conn, "2026-06")
        assert digest["budget_summary"] == ctx["budget_summary"]
        assert all(ctx["budget_summary"][field] is None for field in
                   ("actual_cents", "remaining_cents", "underspend_cents", "over_cents", "remaining_class"))
        assert digest["runway"] is None
        assert not any(str(purpose) in c["category_ids"] for c in digest["planning_insight_cards"])
    client = _client()
    for headers in ({}, {"Authorization": "Bearer generated-insights-test"}):
        page = Document(client.get("/insights?month=2026-06", headers=headers).text).root
        assert "Not all spending is in CAD" in page.text and "not converted" in page.text
        summary, = page.all("section", **{"aria-label": "budget summary"})
        assert "merchant rankings" in summary.text and "monthly summary" in summary.text
        assert "Spending mix" not in page.text and "Top merchants" not in page.text
        assert "$30.00" not in page.text and "Outdated generated summary" not in page.text
        assert not page.all("form", action="/insights/prose/generate")
        assert client.post("/insights/prose/generate", data={"month": "2026-06"}, headers=headers).status_code == 409
    llm = FakeInsightLLM()
    with pytest.raises(ValueError, match="currency"):
        handle_monthly_insight(app_env, {"period_month": "2026-06"}, llm)
    assert llm.calls == 0


def test_same_currency_keeps_non_budget_spending_in_merchant_mix_and_trends(app_env, spending):
    cad, _, purpose = spending
    with engine.write_tx(app_env) as conn:
        _insert_expense(conn, account_id=cad, category_id=purpose, posted_on="2026-06-06",
                        merchant="Shared shop", amount_cents=2000, external_id="other-purpose")
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, "2026-06")
        assert ctx["budget_summary"]["actual_cents"] == 1000  # Only expense-purpose categories have budgets.
        assert [(m["merchant"], m["amount_cents"]) for m in ctx["top_merchants"]] == [("Shared shop", 3000)]
        assert ctx["leisure"]["everyday_cents"] == 3000
        assert [t["category_id"] for t in ctx["trends"]] == [purpose, 5]
        assert any(c["category_ids"] == [str(purpose)] for c in ctx["planning_insight_cards"])


@pytest.mark.parametrize("flow_kind", ["purchase", "income"])
def test_currency_checks_the_actual_trend_baseline(app_env, spending, flow_kind):
    from app.workers.insight_prose import build_digest

    cad, eur, purpose = spending
    with engine.write_tx(app_env) as conn:
        _insert_category_activity(conn, account_id=eur, category_id=purpose, posted_on="2026-05-06",
                                  merchant="Shared shop", signed_amount_cents=-1000 if flow_kind == "purchase" else 1000,
                                  flow_kind=flow_kind, external_id="prior")
        _insert_expense(conn, account_id=cad, category_id=purpose, posted_on="2026-06-06",
                        merchant="Shared shop", amount_cents=4000, external_id="current")
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, "2026-06")
        assert [t["category_id"] for t in ctx["trends"]] == [5]
        assert ctx["top_merchants"][0]["amount_cents"] == ctx["leisure"]["everyday_cents"] == 5000
        assert ctx["budget_summary"]["actual_cents"] == 1000
        # The table joins any previous category kind. Net planning cards only join expenses.
        for cards in (ctx["planning_insight_cards"], repo_budgets.planning_insight_cards(conn, "2026-06"),
                      build_digest(conn, "2026-06")["planning_insight_cards"]):
            assert any(c["category_ids"] == ["5"] for c in cards)
            assert [c["reason_code"] for c in cards if c["category_ids"] == [str(purpose)]] == (
                ["category_new_spending"] if flow_kind == "income" else []
            )
    page = Document(_client().get("/insights?month=2026-06").text).root
    assert "Category trends only compare amounts in CAD" in page.text
    assert "Top merchants" in page.text and "Spending mix" in page.text
    if flow_kind == "purchase":
        result = _client().post("/insights/cards/action", data={
            "card_key": f"category_increase:{purpose}:2026-06", "month": "2026-06", "action": "accepted",
        })
        assert result.status_code == 400


def test_unnamed_foreign_purchase_is_not_a_merchant(app_env, spending):
    _, eur, purpose = spending
    with engine.write_tx(app_env) as conn:
        _insert_expense(conn, account_id=eur, category_id=purpose, posted_on="2026-06-06",
                        merchant="", amount_cents=2000, external_id="unnamed")
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, "2026-06")
        assert [(m["merchant"], m["amount_cents"]) for m in ctx["top_merchants"]] == [("Shared shop", 1000)]
        assert ctx["leisure"] is ctx["budget_summary"]["actual_cents"] is None
    page = Document(_client().get("/insights?month=2026-06").text).root
    assert "Top merchants" in page.text and "merchant rankings" not in page.text


def test_currency_only_affects_participating_history(app_env, spending):
    cad, eur, purpose = spending
    with engine.write_tx(app_env) as conn:
        _insert_expense(conn, account_id=cad, category_id=5, posted_on="2026-05-06",
                        merchant="Shared shop", amount_cents=2000, external_id="prior-shop")
        _insert_category_activity(conn, account_id=eur, category_id=purpose, posted_on="2026-07-06",
                                  merchant="Shared shop", signed_amount_cents=1000,
                                  flow_kind="income", external_id="future-income")
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, "2026-06")
        assert ctx["runway"]["net_cents"] == -1000
        assert next(r for r in ctx["recurring"] if r["merchant"] == "Shared shop")["avg_monthly_cents"] == 1500
    with engine.write_tx(app_env) as conn:
        _insert_expense(conn, account_id=eur, category_id=purpose, posted_on="2026-07-06",
                        merchant="Shared shop", amount_cents=3000, external_id="future-expense")
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, "2026-06")
        assert ctx["runway"] is None and not ctx["recurring"]
        assert ctx["top_merchants"][0]["amount_cents"] == ctx["leisure"]["everyday_cents"] == 1000
        assert ctx["trends"][0]["magnitude_delta_cents"] == -1000
    page = Document(_client().get("/insights?month=2026-07").text).root
    assert "Check currency" in page.text and "No expense activity" not in page.text
