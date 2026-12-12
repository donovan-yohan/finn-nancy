"""FNDS-01: canonical originals in the shared, read-only transaction disclosure."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_documents, repo_statements
from app.ingest.schemas import ExtractedStatement, StatementRow


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("STRICT_LOCAL_MODE", "true")
    monkeypatch.setenv("PLAID_ENABLED", "false")
    monkeypatch.setenv("READ_ONLY", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_originals_browser(tmp_path):
    import os
    import shutil
    import subprocess
    import tempfile

    chrome = Path(os.environ.get("CHROMIUM_BIN", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    if not shutil.which("node") or not chrome.is_file():
        pytest.skip("Node and Chromium required for generated Activity originals")
    result = subprocess.run(
        ["node", "tests/js/activity_sources.test.cjs"], cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "TMPDIR": tempfile.gettempdir(), "ACTIVITY_SOURCES_ARTIFACTS": str(tmp_path)},
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"fullDumpEqual":true' in result.stdout and '"staleStatus":404' in result.stdout
    print(result.stdout)


def _document(conn, root, kind, name, content):
    raw = content.encode()
    storage = hashlib.sha256(raw).hexdigest() + ".txt"
    root.mkdir(parents=True, exist_ok=True)
    (root / storage).write_bytes(raw)
    return repo_documents.insert_source_document(
        conn, kind=kind, original_name=name, storage_ref=storage,
        sha256=hashlib.sha256(raw).hexdigest(), mime_type="text/plain", status="processed",
    )


def _linked_pair(conn, root, transaction_id=3):
    receipt = _document(conn, root, "receipt", "Generated linked receipt.txt", "Generated receipt original")
    statement = _document(conn, root, "statement", "Generated linked statement.csv", "Generated statement original")
    conn.execute("UPDATE transactions SET source_document_id=? WHERE id=?", (receipt, transaction_id))
    txn = conn.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone()
    parsed = ExtractedStatement(
        institution="Generated bank", currency="CAD", statement_period="2026-01", confidence=1.0,
        rows=[StatementRow(posted_on=txn["posted_on"], description="Generated matching line",
                           amount_cents=txn["amount_cents"], is_pending=False)],
    )
    repo_statements.stage_lines(conn, source_document_id=statement, account_id=txn["account_id"], parsed=parsed)
    line = conn.execute("SELECT id FROM statement_lines WHERE source_document_id=?", (statement,)).fetchone()[0]
    repo_statements.set_match(conn, line, status="needs_review", rationale="generated source proof")
    return receipt, statement, line


def _row(text, transaction_id):
    match = re.search(r'id="transaction-' + str(transaction_id) + r'">(.*?)</details>', text, re.S)
    assert match is not None
    return match[1]


def _pinned(text):
    links = re.findall(r'href="(/review/doc/[^"]+)"', text)
    assert all(re.fullmatch(r"/review/doc/\d+/file\?original=[0-9a-f]{64}", link) for link in links)
    return links


def _links(text):
    return [link.partition("?")[0] for link in _pinned(text)]


def _shortcuts(text, row_id, kind="transaction"):
    # Shortcuts share the adjacent review strip, never the native summary.
    following = text.split(f'id="{kind}-{row_id}">', 1)[1].split("</details>", 1)[1]
    strip = re.match(r'\s*<div class="fn-actions activity-row-actions">\s*<div class="tx-shortcuts"[^>]*>(.*?)</div>', following, re.S)
    return strip[1] if strip else ""


def _dump(db):
    with engine.read_conn(db) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        return "\n".join(conn.iterdump())


def test_confirm_match_exposes_both_originals_without_second_expense(app_env):
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        receipt, statement, line = _linked_pair(conn, root)
        before_count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        before_splits = [tuple(r) for r in conn.execute("SELECT * FROM transaction_splits ORDER BY id")]
    from app.web.app import create_app
    client = TestClient(create_app())  # no lifespan/workers
    try:
        pending = client.get("/activity?month=2026-01").text
        assert _links(_shortcuts(pending, 3)) == [f"/review/doc/{receipt}/file"]
        staged = _shortcuts(pending, line, "statement")
        assert _links(staged) == [f"/review/doc/{statement}/file"]
        assert "Statement original" in staged
        from tools.sandbox.runner import reviewed_match_fields
        path = f"/recon/line/{line}/confirm"
        fields = reviewed_match_fields(client, path, "2026-01", 3)
        result = client.post(path, data=fields, follow_redirects=False)
        assert result.status_code == 303, result.text
        with engine.read_conn(app_env) as conn:
            assert conn.execute("SELECT matched_transaction_id FROM statement_lines WHERE id=?", (line,)).fetchone()[0] == 3
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == before_count
            assert [tuple(r) for r in conn.execute("SELECT * FROM transaction_splits ORDER BY id")] == before_splits
        before_get = _dump(app_env)
        for route in ("/activity", "/?month=2026-01", "/transactions"):
            response = client.get(route)
            assert response.status_code == 200
            row = _row(response.text, 3)
            assert _links(row) == [f"/review/doc/{receipt}/file", f"/review/doc/{statement}/file"]
            assert "Receipt: Generated linked receipt.txt" in row
            assert "Statement: Generated linked statement.csv" in row
            assert "-$162.43" in row and "purchase" in row
        for doc, expected in ((receipt, b"Generated receipt original"), (statement, b"Generated statement original")):
            original = client.get(next(link for link in _pinned(row) if link.startswith(f"/review/doc/{doc}/")))
            assert original.status_code == 200
            assert original.content == expected
        assert _dump(app_env) == before_get
    finally:
        client.close()


def _statement_line(conn, document, *, transaction_id: int | None = 3, status="matched", disposition="active", suffix=""):
    return conn.execute(
        """INSERT INTO statement_lines(source_document_id,account_id,posted_on,raw_description,
           amount_cents,row_hash,match_status,matched_transaction_id,review_disposition,statement_period)
           VALUES (?,3,'2026-01-05','Generated matching line',-16243,?,?,?,?,'2026-01')""",
        (document, f"source-proof-{document}-{suffix}", status, transaction_id, disposition),
    ).lastrowid


def test_zero_one_multiple_dedup_and_inactive_edges_never_guess_sources(app_env):
    from app.db import views
    from app.web.app import create_app
    root = Path(get_settings().data_dir)
    hostile = 'Generated <img src=x onerror=alert(1)> & "receipt".txt'
    with engine.write_tx(app_env) as conn:
        receipt = _document(conn, root, "receipt", hostile, "Generated hostile filename original")
        conn.execute("UPDATE transactions SET source_document_id=? WHERE id=3", (receipt,))
        # The schema allows only one active matched/promoted line per transaction.
        promoted = _document(conn, root, "statement", "Generated promoted.csv", "Generated promoted original")
        _statement_line(conn, promoted, status="promoted")

        excluded = []
        for status, disposition, txn in (("unmatched", "active", 3), ("needs_review", "active", 3),
                ("ignored", "active", 3), ("matched", "excluded", 3), ("promoted", "excluded", 3),
                ("matched", "active", 4), ("matched", "active", None)):
            doc = _document(conn, root, "statement", "Generated non-evidence.csv", f"Generated non-evidence {status} {disposition} {txn}")
            _statement_line(conn, doc, status=status, disposition=disposition, transaction_id=txn)
            excluded.append(doc)
        only = _document(conn, root, "receipt", "Generated only receipt.txt", "Generated one source")
        conn.execute("UPDATE transactions SET source_document_id=? WHERE id=6", (only,))
    client = TestClient(create_app())
    try:
        before = _dump(app_env)
        for route in ("/activity", "/?month=2026-01", "/transactions"):
            text = client.get(route).text
            multi = _row(text, 3)
            assert _links(multi) == [f"/review/doc/{receipt}/file", f"/review/doc/{promoted}/file"]
            assert all(f"/review/doc/{doc}/file" not in multi for doc in excluded)
            assert "&lt;img" in multi and "<img" not in multi and "&#34;receipt&#34;" in multi
            single = _row(text, 6)
            assert _links(single) == [f"/review/doc/{only}/file"]
            zero = _row(text, 5)
            assert not _links(zero)
            assert "No linked originals." in zero
            if route.startswith("/?"):
                assert not _shortcuts(text, 3)  # Home retains its existing disclosure.
                continue
            shortcuts = _shortcuts(text, 3)
            assert _links(shortcuts) == _links(multi)
            assert "Receipt original" in shortcuts and "Statement original" in shortcuts
            assert "&lt;img" in shortcuts and "<img" not in shortcuts
            assert _links(_shortcuts(text, 6)) == _links(single)
            assert not _shortcuts(text, 5)
        with engine.read_conn(app_env) as conn:
            rows = views.activity_results(conn, q="weekly groceries")["transactions"]
            assert [source["id"] for source in next(row for row in rows if row["id"] == 3)["originals"]] == [receipt, promoted]
        assert _dump(app_env) == before
    finally:
        client.close()


def test_same_kind_and_filename_still_offer_distinct_visible_choices(app_env):
    from app.web.app import create_app
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        first, second = [_document(conn, root, "statement", "Generated.csv", f"Generated file {n}") for n in (1, 2)]
        conn.execute("UPDATE transactions SET source_document_id=? WHERE id=3", (first,))
        _statement_line(conn, second)
    client = TestClient(create_app())  # no lifespan/workers
    try:
        page = client.get("/activity?q=weekly").text
        choices = _shortcuts(page, 3)
        assert all(f"Generated.csv (#{doc})" in _row(page, 3) for doc in (first, second))
        assert _links(choices) == [f"/review/doc/{doc}/file" for doc in (first, second)]
        assert "visually-hidden" not in choices
        assert all(f"Generated.csv (#{doc})" in choices for doc in (first, second))
    finally:
        client.close()


def test_revoked_match_disappears_while_receipt_original_survives(app_env):
    from app.db import views
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        receipt, statement, line = _linked_pair(conn, root)
        repo_statements.set_match(conn, line, status="matched", transaction_id=3, method="manual")
    with engine.read_conn(app_env) as conn:
        row = next(row for row in views.activity_results(conn)["transactions"] if row["id"] == 3)
        assert [source["id"] for source in row["originals"]] == [receipt, statement]
    with engine.write_tx(app_env) as conn:
        repo_statements.set_match(conn, line, status="unmatched")
    with engine.read_conn(app_env) as conn:
        row = next(row for row in views.activity_results(conn)["transactions"] if row["id"] == 3)
        assert [source["id"] for source in row["originals"]] == [receipt]


def test_real_promotion_deduplicates_transaction_and_line_source(app_env):
    from app.web.app import create_app
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        doc = _document(conn, root, "statement", "Generated booked statement.csv", "Generated booked original")
        line = _statement_line(conn, doc, status="needs_review", transaction_id=None)
    client = TestClient(create_app())
    try:
        result = client.post(f"/recon/line/{line}/promote", data={"month": "2026-01", "flow_kind": "purchase"}, follow_redirects=False)
        assert result.status_code == 303, result.text
        with engine.read_conn(app_env) as conn:
            txn = conn.execute("SELECT matched_transaction_id FROM statement_lines WHERE id=?", (line,)).fetchone()[0]
        text = client.get("/transactions").text
        assert _links(_row(text, txn)) == [f"/review/doc/{doc}/file"]
        shortcuts = _shortcuts(text, txn)
        assert _links(shortcuts) == [f"/review/doc/{doc}/file"]
        assert "Statement original" in shortcuts
    finally:
        client.close()


@pytest.mark.parametrize("kind", ["receipt", "statement"])
def test_keyed_stale_original_refuses_reused_id_and_changed_bytes(app_env, monkeypatch, kind):
    from secrets import token_urlsafe
    from app.db import repo_admin
    from app.web.app import create_app

    token = token_urlsafe(32)
    monkeypatch.setenv("API_TOKEN", token)
    get_settings.cache_clear()
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        doc = _document(conn, root, kind, "Generated.txt", "Generated first")
        if kind == "receipt":
            conn.execute("UPDATE transactions SET source_document_id=? WHERE id=3", (doc,))
            row_id, prefix, subject = 3, "transaction", "ledger:3"
        else:
            line = _statement_line(conn, doc, status="needs_review", transaction_id=None)
            row_id, prefix, subject = line, "statement", f"statement:{line}"
    client = TestClient(create_app(), follow_redirects=False)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        html = client.get("/activity?month=2026-01").text
        link, = _pinned(_shortcuts(html, row_id, prefix))
        details = html.split(f'id="{prefix}-{row_id}">', 1)[1].split("</details>", 1)[0]
        assert f'href="{link}"' in details
        page = client.get("/api/activity?month=2026-01", headers=headers).json()
        row, = [item for item in page["rows"] if item["activity_id"] == subject]
        original = client.get(link, headers=headers)
        assert original.content == b"Generated first" and original.headers["cache-control"] == "no-store"
        digest = hashlib.sha256(original.content).hexdigest()
        assert digest not in link
        assert client.get(link, headers={"Authorization": "Bearer invalid"}).status_code == 401
        assert client.get(link + "&original=", headers=headers).status_code == 404
        assert client.get(link.split("=")[0] + "=", headers=headers).status_code == 404
        blob = root / (digest + ".txt")
        blob.write_bytes(b"Generated changed file")
        assert client.get(link, headers=headers).status_code == 404
        blob.write_bytes(original.content)
        with engine.write_tx(app_env) as conn:
            assert repo_admin.delete_document(conn, doc)["existed"]
            replacement = _document(conn, root, kind, "Generated.txt", "Generated second")
            assert replacement == doc
        assert client.get(f"/review/doc/{doc}/file").content == b"Generated second"
        for auth in ({}, headers):
            refused = client.get(link, headers=auth)
            assert refused.status_code == 404 and b"Generated second" not in refused.content
        ref, = row["originals"] if kind == "receipt" else row["source_refs"]
        assert ref["original_href"] == link
        assert "storage_ref" not in str(row) and "Generated.txt" not in str(row)
    finally:
        client.close()


def test_missing_digest_never_offers_unpinned_activity_link(app_env):
    from app.web.app import create_app

    with engine.write_tx(app_env) as conn:
        doc = conn.execute("INSERT INTO source_documents(kind,storage_ref) VALUES ('statement','generated')").lastrowid
        conn.execute("UPDATE transactions SET source_document_id=? WHERE id=3", (doc,))
        line = _statement_line(conn, doc, status="needs_review", transaction_id=None)
    client = TestClient(create_app())
    try:
        page = client.get("/activity?month=2026-01").text
        assert "unavailable" in _row(page, 3) and "Statement original unavailable." in page
        assert not _shortcuts(page, 3) and not _shortcuts(page, line, "statement")
        assert f"/review/doc/{doc}/file" not in page
    finally:
        client.close()


def test_keyed_original_discovery_and_exact_file_reads(app_env, monkeypatch):
    from secrets import token_urlsafe
    from app.ingest.schemas import ExtractedReceipt
    from app.reconcile.feed import attach_receipt
    from app.web.app import create_app

    token = token_urlsafe(32)
    monkeypatch.setenv("API_TOKEN", token)
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        receipt, statement, line = _linked_pair(conn, root)
        repo_statements.set_match(conn, line, status="matched", transaction_id=3, method="manual")
        excluded = _document(conn, root, "statement", "Generated linked statement.csv", "Generated excluded")
        _statement_line(conn, excluded, disposition="excluded")
        staged = _document(conn, root, "statement", "Generated linked statement.csv", "Generated staged\r\n")
        staged_line = _statement_line(conn, staged, status="needs_review", transaction_id=None)
        assert staged_line != staged  # A line ID is not a file ID.
        only = _document(conn, root, "receipt", "Generated only.txt", "Generated single")
        conn.execute("UPDATE transactions SET source_document_id=? WHERE id=6", (only,))
        # A reviewed late receipt is a separate edge, not the booking's source.
        late = _document(conn, root, "receipt", "Generated late.txt", "Generated attachment")
        receipt_data = ExtractedReceipt(merchant="Generated vendor", purchased_on="2026-01-05",
                                        total_cents=16243, currency="CAD", confidence=1)
        extraction = repo_documents.insert_extraction(
            conn, source_document_id=late, doc_kind="receipt", extracted_json=receipt_data.model_dump_json(),
            confidence=1, external_id="generated-late", proposed_account_id=None,
            proposed_category_id=None, review_status="pending",
        )
        booked = conn.execute("""INSERT INTO transactions(account_id,posted_on,description,amount_cents,
            source,flow_kind,external_id) VALUES (3,'2026-01-05','Generated vendor',-16243,
            'bank_feed','purchase','generated-booking')""").lastrowid
        assert booked is not None
        conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,-16243)", (booked,))
        attach_receipt(conn, extraction_id=extraction, transaction_id=booked, operation_key="generated-attach",
                       reason="Reviewed generated attachment", home_currency="CAD")

    before = _dump(app_env)
    client = TestClient(create_app(), follow_redirects=False)

    def get(path, **params):
        response = client.get(path, params=params or None, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200 and response.headers["X-FN-Caller"] == "api"
        return response

    try:
        for path in ("/api/activity", "/api/finance/transactions/3", f"/review/doc/{receipt}/file"):
            if path.startswith("/api/"):
                assert client.get(path).status_code == 401
            refused = client.get(path, headers={"Authorization": "Bearer generated-invalid"})
            assert refused.status_code == 401 and refused.headers["X-FN-Caller"] == "api_rejected"
        rows = {}
        cursor = ""
        while True:
            page = get("/api/activity", month="2026-01", limit=2, cursor=cursor).json()
            for row in page["rows"]:
                assert row["activity_id"] not in rows and not row["can_review"]
                rows[row["activity_id"]] = row
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert f"statement:{line}" not in rows
        ref, = rows[f"statement:{staged_line}"]["source_refs"]
        activity_page = client.get("/activity?month=2026-01").text
        assert (ref["kind"], ref["id"]) == ("statement", staged_line)
        assert _pinned(_shortcuts(activity_page, staged_line, "statement")) == [ref["original_href"]]
        assert ref["original_href"].startswith(f"/review/doc/{staged}/file?original=")
        assert get(ref["original_href"]).content == b"Generated staged\r\n"

        for txn, expected in ((3, {receipt: b"Generated receipt original", statement: b"Generated statement original"}),
                              (6, {only: b"Generated single"}), (5, {}), (booked, {late: b"Generated attachment"})):
            activity = rows[f"ledger:{txn}"]
            detail = get(f"/api/finance/transactions/{activity['id']}").json()
            assert detail["id"] == txn and detail["amount_cents"] == activity["amount_cents"]
            evidence = detail["evidence"]
            linked = {s["source_document_id"] for s in evidence["statement_lines"]
                      if s["matched_transaction_id"] == txn and s["review_disposition"] == "active"
                      and s["match_status"] in ("matched", "promoted")}
            if detail["source_document_id"] is not None:
                linked.add(detail["source_document_id"])
            linked.update(r["source_document_id"] for r in evidence["bank_receipt_evidence"] if r["transaction_id"] == txn)
            documents = {doc["id"]: doc for doc in evidence["documents"]}
            if txn == 3:
                assert excluded in documents and excluded not in linked
            assert linked == expected.keys()
            originals = activity["originals"]
            assert [item["id"] for item in originals] == sorted(linked)
            assert all(set(item) == {"id", "kind", "original_href"} for item in originals)
            assert [item["original_href"] for item in originals] == _pinned(_shortcuts(activity_page, txn))
            for item in originals:
                doc_id = item["id"]
                raw = get(item["original_href"]).content
                assert raw == expected[doc_id]
                assert hashlib.sha256(raw).hexdigest() == documents[doc_id]["sha256"]
        assert _links(_shortcuts(activity_page, booked)) == [f"/review/doc/{late}/file"]
        assert _links(_row(activity_page, booked)) == [f"/review/doc/{late}/file"]
        assert _dump(app_env) == before
    finally:
        client.close()


def test_page_projection_has_one_batch_read_not_per_row_queries(app_env):
    from app.db import views
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        for index in range(60):
            doc = _document(conn, root, "receipt", f"Generated batch {index}.txt", f"Generated batch original {index}")
            txn = conn.execute("""INSERT INTO transactions(account_id,posted_on,description,amount_cents,source,flow_kind,source_document_id,external_id)
                VALUES (1,'2026-05-01','Generated batch',-123,'manual','purchase',?,?)""", (doc, f"generated-batch-{index}")).lastrowid
            conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,-123)", (txn,))
    with engine.read_conn(app_env) as conn:
        for limit in (1, 6, 50):
            queries = []
            conn.set_trace_callback(queries.append)
            result = views.activity_results(conn, q="Generated batch", limit=limit)
            assert len(queries) == 2, queries  # ledger page + exactly one evidence projection
            assert len(result["transactions"]) == limit
            assert all(len(row["originals"]) == 1 for row in result["transactions"])
            returned = [row["id"] for row in result["transactions"]]
            assert "VALUES " + ",".join(f"({txn})" for txn in returned) in queries[1]
            assert result["next_cursor"].endswith(":" + str(returned[-1]))
        queries = []
        conn.set_trace_callback(queries.append)
        assert views.activity_results(conn, q="missing-generated-batch")["transactions"] == []
        assert len(queries) == 1
        conn.set_trace_callback(None)


def test_gets_are_query_only_full_database_equal_including_cursor_sources(app_env, monkeypatch):
    from app.web.app import create_app
    root = Path(get_settings().data_dir)
    with engine.write_tx(app_env) as conn:
        receipt, statement, line = _linked_pair(conn, root)
        repo_statements.set_match(conn, line, status="matched", transaction_id=3, method="manual")
        for index in range(55):
            txn = conn.execute("""INSERT INTO transactions(account_id,posted_on,description,amount_cents,source,flow_kind,external_id)
                VALUES (1,'2026-05-01','Generated cursor row',-123,'manual','purchase',?)""", (f"generated-cursor-{index}",)).lastrowid
            conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,-123)", (txn,))
    before = _dump(app_env)
    actual_connect = engine.connect
    connections = []
    def query_only(path, **kwargs):
        conn = actual_connect(path, read_only=True)
        connections.append(conn.execute("PRAGMA query_only").fetchone()[0])
        return conn
    def forbidden(*args, **kwargs):
        raise AssertionError("GET entered write transaction")
    monkeypatch.setattr(engine, "connect", query_only)
    monkeypatch.setattr(engine, "write_tx", forbidden)
    client = TestClient(create_app())
    try:
        for route in ("/activity", "/?month=2026-01", "/transactions?category_id=4&report_bucket=expense&category_resolution=accepted"):
            assert client.get(route).status_code == 200
        first = client.get("/transactions")
        cursor_match = re.search(r'hx-get="([^"]+)"', first.text)
        assert cursor_match is not None
        cursor = cursor_match[1].replace("&amp;", "&")
        second = client.get(cursor, headers={"HX-Request": "true"})
        assert second.status_code == 200
        row = _row(second.text, 3)
        assert _links(row) == [f"/review/doc/{receipt}/file", f"/review/doc/{statement}/file"]
        assert _links(_shortcuts(second.text, 3)) == _links(row)
        assert 'id="tx-list"' not in second.text and "<script>" not in second.text
        for link in _pinned(row):
            assert client.get(link).status_code == 200
        assert connections and all(connections)
        assert _dump(app_env) == before
    finally:
        client.close()
