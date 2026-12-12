"""Only the adapter's evidence coordinates belong in keyed review detail."""
import json

from app.db import engine
from app.ingest.structured.service import confirm_import, preview_import
from tests.test_design_evidence import Forms
from tests.test_review import _seed_statement_review
from tests.test_review_api import _get, _snapshot, keyed
from tests.test_structured_imports import _csv, _ofx, _preview_csv


def _detail(keyed, doc):
    document = _get(keyed, f"/api/review/documents/{doc}")
    result = _get(keyed, document["statement_href"])
    assert result["original_href"] == document["original_href"]
    return result


def test_page_locator_matches_pdf_review_link(keyed, app_env):
    doc, _ = _seed_statement_review(app_env, staged_account_id=1)
    result = _detail(keyed, doc)
    line, = result["lines"]
    assert line["source_locator"] == {"kind": "page", "page_number": 1}
    assert line["source_page"] == 1 and result["structured_import"] is None
    assert f"/review/doc/{doc}/file#page=1" in keyed.get(f"/review/statement/{doc}").text


def test_import_locator_is_not_the_form_ordinal_or_sorted_line_position(keyed, app_env):
    preview = _preview_csv(_csv(
        ("2026-06-11", "Generated second", "-10.00", "CAD", "posted", "private-sentinel"),
        ("2026-06-10", "Generated first", "-10.00", "CAD", "posted", "csv-2"),
    )).imported
    imported = confirm_import(preview["id"], expected_revision=preview["revision"])
    doc = imported["source_document_id"]
    before = _snapshot(app_env)
    result = _detail(keyed, doc)
    assert result["structured_import"] == {
        "adapter_version": "mapped-csv/v1", "row_count": 2, "status": "confirmed", "overlap_kind": "none",
    }
    page = f"/review/statement/{doc}"
    forms = Forms(keyed.get(page).text)
    assert [line["source_page"] for line in result["lines"]] == [2, 1]
    for line, row_number in zip(result["lines"], (3, 2), strict=True):
        form = forms.at(f"{page}/row/{line['id']}")
        assert int(form["fields"]["source_page"]["value"]) == line["source_page"]
        assert line["source_locator"] == {"kind": "raw_row", "adapter": "mapped_csv",
                                          "row_number": row_number}
    # A missing ordinal must not silently select the first row.
    invalid = {"expected_review_revision": result["review"]["revision"],
               "source_page": 0, "posted_on": "2026-06-11", "description": "Generated missing row",
               "amount": "-2.00", "currency": "CAD", "reason": "Check evidence"}
    assert keyed.post(f"{page}/row", data=invalid).status_code == 409
    assert _snapshot(app_env) == before


def test_ofx_locator_has_only_known_transaction_coordinates(keyed, app_env):
    preview = preview_import(
        raw=_ofx(("2026-06-10", "Generated shop", "-10.00", "private-sentinel")),
        original_name="statement.ofx", declared_mime="application/x-ofx", account_id=3,
        adapter_kind="ofx",
    ).imported
    imported = confirm_import(preview["id"], expected_revision=preview["revision"])
    line, = _detail(keyed, imported["source_document_id"])["lines"]
    assert line["source_locator"] == {"kind": "raw_row", "adapter": "ofx_xml",
                                      "transaction_index": 1, "tag": "STMTTRN"}


def test_untrusted_locator_fields_never_become_review_evidence(keyed, app_env):
    preview = _preview_csv(_csv(
        ("2026-06-10", "Generated shop", "-20.00", "CAD", "posted", "csv-1"),
    )).imported
    imported = confirm_import(preview["id"], expected_revision=preview["revision"])
    doc = imported["source_document_id"]
    valid = {"kind": "raw_row", "adapter": "mapped_csv", "row_number": 2}
    extra = dict(valid, detail="private-sentinel", card_last4="private-sentinel")
    locators = [extra, dict(extra, row_number=True), dict(extra, row_number="private-sentinel"),
                dict(extra, adapter="private-sentinel"), ["private-sentinel"]]
    with engine.write_tx(app_env) as conn:
        conn.executemany("""INSERT INTO statement_source_anchors(
            statement_review_id, locator_kind, locator_json, source_sha256, created_by
        ) VALUES (?, 'raw_row', ?, ?, 'fixture')""", [
            (imported["statement_review_id"], json.dumps(item), imported["source_sha256"])
            for item in locators
        ])
    for ordinal in range(2, 2 + len(locators)):
        review = _detail(keyed, doc)["review"]
        added = keyed.post(f"/review/statement/{doc}/row", data={
            "expected_review_revision": review["revision"], "source_page": ordinal,
            "description": f"Generated row {ordinal}", "amount": "-2.00", "currency": "CAD",
            "posted_on": "2026-06-11", "reason": "Check evidence",
        })
        assert added.status_code == 303
    lines = _detail(keyed, doc)["lines"]
    assert [line["source_locator"] for line in lines] == [valid, valid, None, None, None, None]
