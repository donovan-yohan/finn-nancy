"""Statement forms and keyed reads must describe the same reviewed rows."""
import pytest

from app.db import engine, repo_close
from tests.test_design_evidence import Forms
from tests.test_review import _seed_statement_review
from tests.test_review_api import _get, _path, _snapshot, keyed
from tests.test_structured_import_web import _statement_browser


def _approval(client, path):
    page = client.get(path)
    assert page.status_code == 200
    form = Forms(page.text).at(f"{path}/approve")
    assert "disabled" not in form["buttons"][0]
    return {key: item.get("value", "") for key, item in form["fields"].items()}


def test_held_approval_cannot_accept_an_unseen_merchant_edit(keyed, app_env):
    flow = keyed.get("/api/help").json()["workflows"]["correct_statement"]
    doc, _ = _seed_statement_review(app_env, staged_account_id=1)
    path = _path(flow, flow["start"], doc_id=doc)
    ui = _statement_browser(keyed.app, follow_redirects=False)
    page = f"/review/statement/{doc}"
    approve = _path(flow, "POST /review/statement/{doc_id}/approve", doc_id=doc)
    held = _approval(ui, page)
    statement = _get(keyed, path)
    line, = statement["lines"]
    assert int(held["expected_revision"]) == statement["review"]["revision"]
    command = _path(flow, "POST /review/statement/{doc_id}/row/{line_id}",
                    doc_id=doc, line_id=line["id"])
    correction = {
        "expected_review_revision": statement["review"]["revision"],
        "expected_line_revision": line["review_revision"],
        "source_page": line["source_page"], "posted_on": line["posted_on"],
        "amount": "-12.50", "currency": line["currency"],
        "description": "Generated revised shop", "reason": "Verified source merchant",
    }
    assert keyed.post(command, data=correction).status_code == 303
    edited = _get(keyed, path)
    assert edited["completeness"]["complete"] and edited["review"]["review_state"] == "pending"
    assert edited["lines"][0]["description"] == correction["description"]
    before = _snapshot(app_env)
    refused = ui.post(approve, data=held)
    assert refused.status_code == 409 and "statement review changed" in refused.text
    assert keyed.post(approve, data=held).status_code == 409
    assert _snapshot(app_env) == before

    fresh = _approval(ui, page)
    assert int(fresh["expected_revision"]) == edited["review"]["revision"] == 2
    assert ui.post(approve, data=fresh).status_code == 303
    approved = _get(keyed, path)
    assert approved["review"]["review_state"] == "approved"
    assert approved["expectation"]["lifecycle_state"] == "reviewed"
    assert approved["lines"] == edited["lines"]
    with engine.read_conn(app_env) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE source_document_id=? "
                            "AND type='reconcile_document'", (doc,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM account_balance_assertions "
                            "WHERE source_document_id=?", (doc,)).fetchone()[0] == 1

    before = _snapshot(app_env)
    assert keyed.post(approve, data=held).status_code == 409
    assert keyed.post(approve, data=fresh).status_code == 303  # exact retry
    assert _snapshot(app_env) == before

    correction.update(expected_review_revision=approved["review"]["revision"],
                      expected_line_revision=approved["lines"][0]["review_revision"],
                      description="Generated final shop")
    assert keyed.post(command, data=correction).status_code == 303
    reopened = _get(keyed, path)
    assert reopened["review"]["review_state"] == "pending"
    assert reopened["review"]["revision"] == approved["review"]["revision"] + 1
    assert reopened["expectation"]["lifecycle_state"] == "received"
    assert reopened["audit"][1]["event_kind"] == "review_reopened"
    before = _snapshot(app_env)
    assert keyed.post(approve, data=fresh).status_code == 409
    assert _snapshot(app_env) == before
    assert keyed.post(approve, data=_approval(ui, page)).status_code == 303
    assert _get(keyed, path)["review"]["review_state"] == "approved"


@pytest.mark.parametrize("browser, legacy", [(False, False), (True, False), (False, True)])
def test_locked_sibling_refuses_held_statement_forms(keyed, app_env, browser, legacy):
    flow = keyed.get("/api/help").json()["workflows"]["correct_statement"]
    doc, extraction = _seed_statement_review(app_env, staged_account_id=1)
    inbox_actions = {f"/review/{extraction}/approve-statement", f"/review/{extraction}/reject"}
    path = _path(flow, flow["start"], doc_id=doc)
    page = _path(flow, "GET /review/statement/{doc_id}", doc_id=doc)
    client = _statement_browser(keyed.app, follow_redirects=False) if browser else keyed
    add = {"expected_review_revision": 1, "source_page": 1, "posted_on": "2026-05-31",
           "description": "Generated carryover", "amount": "0.00", "currency": "CAD",
           "reason": "Verified source"}
    assert keyed.post(f"{page}/row", data=add).status_code == 303
    may, june = _get(keyed, path)["lines"]
    if legacy:
        # Even an excluded sibling participates in the review update trigger.
        assert keyed.post(f"{page}/row/{may['id']}/exclude", data={
            "expected_review_revision": 2, "expected_line_revision": may["review_revision"],
            "reason": "Not a charge",
        }).status_code == 303
    held = _get(keyed, path)
    review = held["review"]
    assert review["period_month"] == "2026-06" and review["review_state"] == "pending"
    assert held["period_locked"] is False
    row = _path(flow, "POST /review/statement/{doc_id}/row/{line_id}", doc_id=doc, line_id=june["id"])
    assert june["posted_on"] == "2026-06-10" and june["amount_cents"] == -1250
    if browser:
        fields = Forms(client.get(page).text).at(row)["fields"]
        correction = {name: field.get("value", "") for name, field in fields.items() if name != "is_pending"}
        assert correction["posted_on"] == june["posted_on"]
        assert int(correction["expected_review_revision"]) == review["revision"]
    else:
        correction = {"expected_review_revision": review["revision"], "expected_line_revision": june["review_revision"],
                      "source_page": june["source_page"], "posted_on": june["posted_on"],
                      "amount": "-12.50", "currency": june["currency"]}
    correction.update(description="Generated corrected shop", reason="Verified merchant")
    with engine.write_tx(app_env) as conn:
        if legacy:
            conn.execute("INSERT INTO closed_periods(month, status) VALUES ('2026-05', 'closed')")
        else:
            repo_close.mark_closed(conn, "2026-05")
        assert not repo_close.is_month_locked(conn, "2026-06")

    before = _snapshot(app_env)
    commands = [
        (f"/review/{extraction}/approve-statement", {"account_id": "1"}),
        (f"/review/{extraction}/reject", {}),
        (row, correction),
        (f"{row}/exclude", {"expected_review_revision": review["revision"],
                            "expected_line_revision": june["review_revision"], "reason": "Checked source"}),
        (f"{page}/row", dict(add, expected_review_revision=review["revision"], posted_on="2026-06-11")),
        (f"{page}/metadata", {"expected_revision": review["revision"], "source_page": 1,
                              "account_id": review["account_id"], "reason": "Verified account"}),
        (f"{page}/approve", {"expected_revision": review["revision"], "reason": "Checked source",
                             "override_reason": "Confirmed extra no-charge row"}),
        (f"{page}/archive", {"reason": "Duplicate document"}),
    ]
    if legacy:
        excluded = next(line for line in held["lines"] if line["id"] == may["id"])
        commands.append((f"{page}/row/{may['id']}/restore", {
            "expected_review_revision": review["revision"], "expected_line_revision": excluded["review_revision"],
            "reason": "Include carryover",
        }))
    for command, data in commands:
        refused = client.post(command, data=data)
        assert refused.status_code == 409 and "2026-05 is closed" in refused.text, command
        assert _snapshot(app_env) == before
    assert _get(keyed, path) == dict(held, period_locked=True)
    inspection = client.get(page).raise_for_status().text
    assert '2026-05 is closed' in inspection and june['description'] in inspection
    assert not any(form['action'].startswith(page + '/') for form in Forms(inspection).forms)
    inbox = client.get('/review').raise_for_status().text
    assert f'href="{page}"' in inbox
    assert inbox_actions.isdisjoint(form['action'] for form in Forms(inbox).forms)
    assert '2026-05 is closed' in inbox and 'View source, metadata, and rows' in inbox

    with engine.write_tx(app_env) as conn:
        repo_close.reopen(conn, "2026-05", reason="Authorized correction")
        # A stale compatibility row cannot overrule the audited reopen.
        conn.execute("UPDATE closed_periods SET status='closed' WHERE month='2026-05'")
        repo_close.mark_closed(conn, "2026-07")  # issue date only
    assert _get(keyed, path) == held
    assert Forms(client.get(page).text).at(row)['method'] == 'post'
    reopened = client.get('/review').raise_for_status().text
    assert inbox_actions <= {form['action'] for form in Forms(reopened).forms}
    assert '2026-05 is closed' not in reopened
    assert client.post(row, data=correction).status_code == 303
    updated = _get(keyed, path)
    assert updated["review"] == dict(review, revision=review["revision"] + 1)
    changed = next(line for line in updated["lines"] if line["id"] == june["id"])
    assert changed["description"] == correction["description"]
    assert changed["review_revision"] == june["review_revision"] + 1
    assert client.post(row, data=correction).status_code == 409


def test_add_row_still_reports_another_statements_duplicate(keyed, app_env):
    _seed_statement_review(app_env, staged_account_id=1)
    doc, _ = _seed_statement_review(app_env, staged_account_id=1, rows=False)
    before = _snapshot(app_env)
    response = keyed.post(f"/review/statement/{doc}/row", data={
        "expected_review_revision": 1, "source_page": 1, "posted_on": "2026-06-10",
        "description": "Corner Store", "amount": "-12.50", "currency": "CAD", "reason": "Checked source",
    })
    assert response.status_code == 409 and "duplicates another active statement row" in response.text
    assert _snapshot(app_env) == before


def test_row_membership_changes_invalidate_approval_even_after_restore(keyed, app_env):
    doc, _ = _seed_statement_review(app_env, staged_account_id=1)
    path = f"/api/review/statements/{doc}"
    page = f"/review/statement/{doc}"
    add = {"expected_review_revision": 1, "source_page": 1, "posted_on": "2026-06-11",
           "description": "Generated missing row", "amount": "0.00", "currency": "CAD",
           "reason": "Source includes a no-charge transaction"}
    assert keyed.post(f"{page}/row", data=add).status_code == 303
    current = _get(keyed, path)
    assert current["review"]["revision"] == 2
    added = next(line for line in current["lines"] if line["description"] == add["description"])
    row = f"{page}/row/{added['id']}"
    for operation, revision, disposition in [("exclude", 2, "excluded"), ("restore", 3, "active")]:
        form = {"expected_review_revision": revision,
                "expected_line_revision": added["review_revision"], "reason": "Checked source"}
        assert keyed.post(f"{row}/{operation}", data=form).status_code == 303
        current = _get(keyed, path)
        assert current["review"]["revision"] == revision + 1
        added = next(line for line in current["lines"] if line["id"] == added["id"])
        assert added["review_disposition"] == disposition
        before = _snapshot(app_env)
        unchanged = dict(form, expected_review_revision=current["review"]["revision"],
                         expected_line_revision=added["review_revision"])
        assert keyed.post(f"{row}/{operation}", data=unchanged).status_code == 303
        assert keyed.post(f"{page}/row", data=add).status_code == 409
        assert _snapshot(app_env) == before
    assert not current["completeness"]["hard_blockers"]
    approval = {"reason": "Checked source", "override_reason": "Confirmed extra no-charge row"}
    for stale in (1, 2, 3):
        refusal = keyed.post(f"{page}/approve", data=dict(approval, expected_revision=stale))
        assert refusal.status_code == 409 and "statement review changed" in refusal.text
        assert _snapshot(app_env) == before
    assert keyed.post(f"{page}/approve", data=dict(approval, expected_revision=4)).status_code == 303
    assert _get(keyed, path)["review"]["review_state"] == "approved_with_override"
