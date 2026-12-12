"""Adjacent household comparisons through the real routes and immutable close store."""
from urllib.parse import urljoin

import pytest

from app.db import engine, repo_period_policy, repo_period_statements
from app.reporting.period_statements import build_period_statement, period_statement_snapshot_payload
from tests.test_design_close import _client, document, one
from tests.test_period_statements import MONTH, _known_exception, _seed_golden_month
from tests.test_period_statements_adversarial import _row

PRIOR = "2026-05"


def freeze(db, month, *, currency="CAD", exception=False, transform=None, key="first"):
    with engine.write_tx(db) as conn:
        report = build_period_statement(conn, month=month, home_currency=currency)
        issues = []
        if exception:
            issue = dict(_known_exception(), affected_ids={"month": month}, subject_id=month)
            repo_period_policy.acknowledge_preclose_exception(
                conn, month, issue, actor="fixture", reason=f"reviewed {month} ({key})", operation_key=f"ack:{month}:{key}"
            )
            issues.append(issue)
        payload = period_statement_snapshot_payload(
            report, close_state="closed_with_exceptions" if issues else "clean_closed",
            exception_types=[i["exception_type"] for i in issues],
        )
        row = repo_period_policy.close_period(
            conn, month, snapshot=transform(payload) if transform else payload, exceptions=issues,
            actor="fixture", reason="freeze synthetic month", operation_key=f"freeze:{month}:{key}",
        )
        return f"/statements/frozen/{month}/{row['id']}/{row['snapshot_digest']}"


def reopen(db, month):
    with engine.write_tx(db) as conn:
        repo_period_policy.reopen_period(conn, month, actor="fixture", reason="review", operation_key=f"reopen:{month}")


def seed_pair(db):
    # June includes linked refund and neutral transfers. May includes a purchase
    # with two distinct category splits on a single transaction.
    _seed_golden_month(db)
    with engine.write_tx(db) as conn:
        account = conn.execute("SELECT id FROM accounts WHERE name='Chequing'").fetchone()[0]
        groceries = conn.execute("SELECT id FROM categories WHERE name='Groceries'").fetchone()[0]
        other = conn.execute("SELECT id FROM categories WHERE name='Uncategorized'").fetchone()[0]
        salary = conn.execute("SELECT id FROM categories WHERE name='Salary'").fetchone()[0]
        purchase, split, _ = _row(conn, account_id=account, category_id=groceries, posted_on=PRIOR+"-05",
                                  cents=-246055, flow_kind="purchase", key="May purchase")
        conn.execute("UPDATE transaction_splits SET amount_cents=-246000 WHERE id=?", (split,))
        conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES(?,?,-55)", (purchase,other))
        _row(conn, account_id=account, category_id=salary, posted_on=PRIOR+"-04", cents=123,
             flow_kind="income", key="May income")
    return {m: freeze(db, m, exception=True) for m in [PRIOR, MONTH]}


def test_comparison_matches_four_frozen_metrics_and_both_close_disclosures(empty_db, monkeypatch):
    pins = seed_pair(empty_db)
    client = _client(empty_db, monkeypatch)
    anchor = document(client.get(f"/statements?month={MONTH}"))
    url = f"/statements/compare?month={MONTH}"
    assert one(anchor, "a", href=url).text == "Compare with previous month"
    def forbid_live(*args, **kwargs):
        pytest.fail("comparison or pinned disclosure loaded live ledger evidence")
    monkeypatch.setattr(repo_period_statements, "load_period_evidence", forbid_live)
    monkeypatch.setattr(repo_period_policy, "list_current_exceptions", forbid_live)
    root = document(client.get(url))
    for metric, amounts, change in [
        ("income", ["$1.23", "$5,018.40"], "+$5,017.17 CAD · more income"),
        ("net-money-out", ["$2,460.55", "$2,308.10"], "-$152.45 CAD · less net money out"),
    ]:
        section = one(root, "section", id=f"compare-{metric}")
        assert change in section.text
        for (month, pin), amount in zip(pins.items(), amounts, strict=True):
            href = f"{pin}#evidence-{metric}"
            assert " ".join(one(section, "a", href=href).text.split()) == f"{month} {amount} CAD"
            pinned = document(client.get(href))
            assert not any(a.attrs["href"].startswith("/statements/export") for a in pinned.find_all("a"))
            target = one(pinned, "article", id=f"evidence-{metric}")
            assert one(target, "strong").text == f"{amount} CAD"
            assert target.find_all("details") and any(a.attrs["href"].startswith("#report-row-") for a in target.find_all("a"))
            if metric == "net-money-out":
                labels = [a.text for a in target.find_all("a") if a.attrs["href"].startswith("#report-row-")]
                if month == PRIOR:
                    assert len(labels) == 2 and all("May purchase" in label for label in labels)
                else:
                    assert any("REFUND" in label for label in labels) and not any("Transfer" in label for label in labels)
    for month, pin in pins.items():
        inline = one(root, "section", **{"aria-labelledby": "close-" + month})
        close = one(document(client.get(pin)), id="close-evidence")
        for owner in (inline, close):
            issue = one(owner, "article")
            assert "fixture expense still needs human review" in issue.text
            assert month in issue.text and "$64.20" in issue.text
            assert "Acknowledged at close by fixture" in issue.text and "reviewed" in issue.text
            assert not issue.find_all("a")


@pytest.mark.parametrize("kind", ["exception", "acknowledgement", "snapshot"])
def test_follow_captured_close_evidence_after_reclose(empty_db, monkeypatch, kind):
    # Independent ID spaces: a later receipt on April shifts the May ack ID.
    freeze(empty_db, "2026-04", exception=True)
    with engine.write_tx(empty_db) as conn:
        april, = repo_period_policy.list_current_exceptions(conn, "2026-04")
        repo_period_policy.acknowledge_exception(conn, april["id"], actor="fixture", reason="second review",
                                                operation_key="fixture:april-later")
    reopen(empty_db, "2026-04")
    pins = seed_pair(empty_db)
    with engine.read_conn(empty_db, read_only=True) as conn:
        may, = repo_period_policy.list_current_exceptions(conn, PRIOR)
        assert may["acknowledgement_id"] != may["id"]
        identity = {"exception": may["id"], "acknowledgement": may["acknowledgement_id"],
                    "snapshot": repo_period_policy.get_state(conn, PRIOR)["snapshot_id"]}[kind]
    client = _client(empty_db, monkeypatch)
    comparison = document(client.get(f"/statements/compare?month={MONTH}"))
    metric_url = one(comparison, "a", href=pins[PRIOR] + "#evidence-income").attrs["href"]
    metric = one(document(client.get(metric_url)), id="evidence-income")
    link, = [a for a in metric.find_all("a") if f"#close-{kind}-" in a.attrs["href"]]
    detail = urljoin(metric_url, link.attrs["href"])
    target = detail.split("#")[1]
    assert target == f"close-{kind}-{identity}"
    original = one(document(client.get(detail)), id=target)
    assert {"exception": "fixture expense still needs human review",
            "acknowledgement": f"reviewed {PRIOR} (first)", "snapshot": "freeze synthetic month"}[kind] in original.text

    reopen(empty_db, PRIOR)
    replacement = freeze(empty_db, PRIOR, exception=True, key="replacement")
    assert replacement != pins[PRIOR]
    assert f"reviewed {PRIOR} (replacement)" in document(client.get(replacement)).text
    stale = client.get(detail)
    assert stale.status_code == 409
    assert "changed" in stale.text and f'id="{target}"' not in stale.text
    assert "(replacement)" not in stale.text and 'id="evidence-income"' not in stale.text


def test_frozen_receipt_survives_later_acknowledgement_on_same_close(empty_db, monkeypatch):
    pin = seed_pair(empty_db)[PRIOR]
    client = _client(empty_db, monkeypatch)
    with engine.write_tx(empty_db) as conn:
        item, = repo_period_policy.list_current_exceptions(conn, PRIOR)
        old = item["acknowledgement_id"]
        repo_period_policy.withdraw_acknowledgement(conn, old, actor="fixture", reason="later review",
                                                    operation_key="fixture:withdraw")
        new = repo_period_policy.acknowledge_exception(conn, item["id"], actor="Later reviewer",
                                                      reason="later review", operation_key="fixture:later")["id"]
    for url in (pin, f"/statements/compare?month={MONTH}"):
        root = document(client.get(url))
        assert "Acknowledged at close by fixture" in one(root, id=f"close-acknowledgement-{old}").text
        assert not root.find_all(id=f"close-acknowledgement-{new}") and "Later reviewer" not in root.text
    current = document(client.get(f"/close?month={PRIOR}"))
    assert "Later reviewer" in one(current, id=f"close-acknowledgement-{new}").text


def test_pinned_account_scope_and_current_workflow_are_distinct(empty_db, monkeypatch):
    pin = seed_pair(empty_db)[PRIOR]
    client = _client(empty_db, monkeypatch)
    page = document(client.get(pin))
    accounts = one(page, id="liquid-policy").find_all("a")
    assert accounts and all(a.attrs["href"].startswith(pin + "?account_id=") for a in accounts)
    account = accounts[0].attrs["href"]
    scoped = document(client.get(account))
    assert one(scoped, id="period-scope-title").text == one(accounts[0], "strong").text + " totals"
    assert one(scoped, "a", href=pin).text == "household statement"
    assert client.get(pin + "?account_id=999999").status_code == 404
    actions = [a.attrs["href"] for a in one(page, "main").find_all("a")]
    assert not any(h.startswith(("/close?", "/txn/", "/categories#", "/statements/export")) for h in actions)
    current = document(client.get(f"/statements?month={PRIOR}"))
    assert any(a.attrs["href"].startswith(f"/close?month={PRIOR}#close-exception-") for a in current.find_all("a"))
    assert one(page, "a", href=f"/statements?month={PRIOR}").text == "View the current statement"
    assert "Select any total to inspect" not in current.text and "Evidence IDs" in current.text
    reopen(empty_db, PRIOR)
    freeze(empty_db, PRIOR, exception=True, key="new")
    assert client.get(account).status_code == 409


def test_year_boundary_zero_and_stale_evidence(empty_db, monkeypatch):
    dec = freeze(empty_db, "2025-12")
    freeze(empty_db, "2026-01")
    client = _client(empty_db, monkeypatch)
    url = "/statements/compare?month=2026-01"
    assert client.get("/statements/compare", params={"month": " 2026-01 "}).status_code == 400
    root = document(client.get(url))
    assert root.text.count("$0.00 CAD · no change") == 2
    link = one(root, "a", href=dec+"#evidence-net-money-out").attrs["href"]
    reopen(empty_db, "2025-12")
    for target in [link, url]:
        blocked = client.get(target)
        assert blocked.status_code == 409 and "2025-12" in blocked.text and "reopened" in blocked.text
        assert "$0.00" not in blocked.text
    replacement = freeze(empty_db, "2025-12", key="again")
    assert replacement != dec and client.get(replacement).status_code == 200
    assert client.get(link).status_code == 409 and "changed" in client.get(link).text


def test_both_missing_no_skip_back_and_open_month(empty_db, monkeypatch):
    freeze(empty_db, "2026-04")
    client = _client(empty_db, monkeypatch)
    url = f"/statements/compare?month={MONTH}"
    blocked = client.get(url)
    assert blocked.status_code == 409
    assert all(f"{m}: no statement" in blocked.text for m in (MONTH, PRIOR))
    reopen(empty_db, "2026-04")
    _seed_golden_month(empty_db)
    blocked = client.get(url)
    assert blocked.status_code == 409 and f"{MONTH}: open" in blocked.text and "$" not in blocked.text.split('<main')[-1].split('</main>')[0]


@pytest.mark.parametrize('bad,reason', [
    (lambda p: {}, 'predates'),
    (lambda p: {"fn148_period_statement": {"invalid": True}}, 'invalid'),
    (lambda p: {"fn148_period_statement": dict(p["fn148_period_statement"], report_digest="wrong")}, 'digest'),
])
def test_bad_frozen_reports_do_not_render_totals(empty_db, monkeypatch, bad, reason):
    freeze(empty_db, MONTH)
    pin = freeze(empty_db, PRIOR, transform=bad)
    client = _client(empty_db, monkeypatch)
    for url in [pin, f"/statements/compare?month={MONTH}"]:
        blocked = client.get(url)
        assert blocked.status_code == 409 and PRIOR in blocked.text and reason in blocked.text
        assert 'id="compare-income"' not in blocked.text and 'id="total-income"' not in blocked.text


def test_currency_mismatch_names_both_months_without_deltas(empty_db, monkeypatch):
    freeze(empty_db, MONTH)
    freeze(empty_db, PRIOR, currency="EUR")
    blocked = _client(empty_db, monkeypatch).get(f"/statements/compare?month={MONTH}")
    assert blocked.status_code == 409 and f"{MONTH} uses CAD" in blocked.text and f"{PRIOR} uses EUR" in blocked.text
    assert 'id="compare-income"' not in blocked.text


def test_comparison_uses_one_wal_view_across_a_committed_reopen(empty_db, monkeypatch):
    for month in (PRIOR, MONTH):
        freeze(empty_db, month)
    original = repo_period_statements.close_evidence
    calls = []
    def interleave(conn, *, month, at_close):
        result = original(conn, month=month, at_close=at_close)
        if not calls:
            reopen(empty_db, MONTH if month == PRIOR else PRIOR)
        calls.append(month)
        return result
    monkeypatch.setattr(repo_period_statements, "close_evidence", interleave)
    client = _client(empty_db, monkeypatch)
    url = f"/statements/compare?month={MONTH}"
    assert client.get(url).status_code == 200 and set(calls) == {PRIOR, MONTH}
    assert client.get(url).status_code == 409

def test_integral_but_wrong_month_or_metric_currency_fails_closed(empty_db, monkeypatch):
    # Both bodies have real producer digests. A digest alone does not bind a
    # report to the selected calendar month or a metric to the household unit.
    may = build_period_statement(empty_db, month=PRIOR, home_currency="CAD")
    wrong_amount = may.household.income.model_copy(update={"currency": "EUR"})
    mixed = may.model_copy(update={"household": may.household.model_copy(update={"income": wrong_amount})})
    for month, body in [(MONTH, may), (PRIOR, mixed)]:
        freeze(empty_db, month, transform=lambda _, r=body: period_statement_snapshot_payload(r, close_state="clean_closed"))
    response = _client(empty_db, monkeypatch).get(f"/statements/compare?month={MONTH}")
    assert response.status_code == 409
    assert f"{MONTH}: frozen statement month or close state mismatch" in response.text
    assert f"{PRIOR}: invalid frozen metric currency" in response.text
    assert 'id="compare-income"' not in response.text


def test_pinned_evidence_checks_digest_and_snapshot_id_separately(empty_db, monkeypatch):
    pin = freeze(empty_db, MONTH)
    path, id_, digest = pin.rsplit("/", 2)
    client = _client(empty_db, monkeypatch)
    for stale in [f"{path}/{id_}/{'0' * 64}", f"{path}/{int(id_) + 1}/{digest}"]:
        response = client.get(stale + "#evidence-income")
        assert response.status_code == 409 and "snapshot has changed" in response.text
        assert 'id="evidence-income"' not in response.text
