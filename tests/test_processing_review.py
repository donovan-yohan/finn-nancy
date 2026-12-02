"""File-specific handoffs, with real review material and no worker or provider."""
from html import unescape
import re
from urllib.parse import urlsplit

import pytest

from fastapi.testclient import TestClient

from app.db import engine, repo_documents
from app.web.app import create_app
from tests.test_design_evidence import seed_evidence
from tests.test_structured_import_web import _preview


def row(html, doc):
    return html.split(f'data-server-document-id="{doc}"', 1)[1].split("</article>", 1)[0]


def handoff(html, doc):
    match = re.search(r'href="([^"]+)"[^>]*>Review (receipt|statement|import)</a>', row(html, doc))
    assert match is not None, f"missing review for document {doc}"
    return unescape(match[1])


def test_processing_links_only_to_the_selected_material(app_env):
    client = TestClient(create_app())
    ids = seed_evidence(app_env)
    response = _preview(client, b"date,description,amount,currency,pending,fitid\n2026-06-10,Generated,-10.00,CAD,posted,generated-1\n")
    assert response.status_code == 303
    with engine.read_conn(app_env) as conn:
        imported = conn.execute("SELECT * FROM structured_statement_imports").fetchone()
    with engine.write_tx(app_env) as conn:
        other = repo_documents.insert_source_document(conn, kind="receipt", original_name="waiting.jpg",
            storage_ref="waiting", sha256="d" * 64, mime_type="image/jpeg")
    with engine.read_conn(app_env) as observer:
        version = observer.execute("PRAGMA data_version").fetchone()[0]
        listing = client.get("/processing").text
        assert 'href="/review"' not in row(listing, other)
        assert "Processing" in row(listing, other)
        for doc, action in [(ids["receipt"], f'/review/{ids["extraction"]}/approve'),
                            (ids["statement"], f'/review/statement/{ids["statement"]}/metadata'),
                            (imported["source_document_id"], f'/review/import/{imported["id"]}/confirm')]:
            response = client.get(handoff(listing, doc))
            assert response.status_code == 200
            assert f'action="{action}"' in response.text
            assert "Back to Processing" in response.text
            assert 'id="selected-file" tabindex="-1"' in response.text
        assert observer.execute("PRAGMA data_version").fetchone()[0] == version


def back_link(editor):
    match = re.search(r'href="([^"]+)">Back to Processing</a>', editor)
    assert match
    return unescape(match[1])


def receipt(conn, name, sha, *, status="needs_review", merchant="Generated market"):
    from app.ingest.schemas import ExtractedReceipt

    doc = repo_documents.insert_source_document(conn, kind="receipt", original_name=name,
        storage_ref=f"generated/{sha}", sha256=sha, mime_type="text/plain", status=status)
    extraction = repo_documents.insert_extraction(conn, source_document_id=doc, doc_kind="receipt",
        extracted_json=ExtractedReceipt(merchant=merchant, currency="CAD", total_cents=125,
            purchased_on="2026-06-13").model_dump_json(), confidence=.5, external_id="",
        proposed_account_id=None, proposed_category_id=None, review_status="pending")
    return doc, extraction


def test_processing_reads_selected_files_in_one_query(empty_db):
    with engine.write_tx(empty_db) as conn:
        oldest, _ = receipt(conn, "first.txt", "a" * 64)
        done, _ = receipt(conn, "done.txt", "b" * 64, status="processed")
        newest, _ = receipt(conn, "last.txt", "c" * 64)
        conn.execute("""INSERT INTO capture_submissions(client_capture_id,source_document_id,sha256,channel)
                        VALUES ('generated-ack',?,?,'web')""", (oldest, "a" * 64))

    with engine.read_conn(empty_db) as conn:
        conn.execute("PRAGMA query_only=ON")
        statements = []
        conn.set_trace_callback(statements.append)
        page = repo_documents.processing_documents(conn, offset=1, limit=2)
        assert [d["id"] for d in page] == [oldest, done]  # newest unfinished row was skipped
        assert len(statements) == 1
        assert repo_documents.processing_document(conn, oldest) == page[0]
        assert repo_documents.processing_capture_document(conn, oldest, "generated-ack") == page[0]
        assert repo_documents.processing_capture_document(conn, newest, "generated-ack") is None
        assert len(statements) == 4
        for index, doc in enumerate((newest, oldest, done)):
            location = repo_documents.processing_location(conn, doc)
            assert location is not None and location["ahead"] == index
            assert set(location.keys()) == {"id", "sha256", "storage_ref", "ahead"}
        assert len(statements) == 7


def test_processing_rechecks_material_and_never_replaces_a_missing_selection(app_env):
    client = TestClient(create_app())
    with engine.write_tx(app_env) as conn:
        peer, _ = receipt(conn, "same.txt", "a" * 64, merchant="Other market")
        doc, extraction = receipt(conn, "same.txt", "b" * 64)
    listing = client.get("/processing").text
    old = handoff(listing, doc)
    assert old != handoff(listing, peer)
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE ingest_extractions SET extracted_json='[]' WHERE id=?", (extraction,))
    assert "No review available" in row(client.get("/processing").text, doc)
    assert client.get(old).status_code == 409
    with engine.write_tx(app_env) as conn:
        conn.execute("DELETE FROM ingest_extractions WHERE id=?", (extraction,))
        conn.execute("DELETE FROM source_documents WHERE id=?", (doc,))
    missing = client.get(old)
    assert missing.status_code == 404
    assert "Back to Processing" in missing.text and 'action="/review/' not in missing.text
    with engine.write_tx(app_env) as conn:
        replacement, _ = receipt(conn, "same.txt", "c" * 64, merchant="Replacement shop")
    assert replacement == doc  # Real SQLite ROWID reuse, even for the same displayed name.
    stale = client.get(old)
    assert stale.status_code == 409
    assert 'action="/review/' not in stale.text and 'Replacement shop' not in stale.text
    assert 'Other market' not in stale.text
    assert client.get(handoff(client.get("/processing").text, doc)).status_code == 200


def test_processing_poll_exposes_new_review_beyond_page_one(app_env):
    client = TestClient(create_app())
    with engine.write_tx(app_env) as conn:
        doc, extraction = receipt(conn, "early.txt", "f" * 64, status="staged")
        conn.execute("""INSERT INTO capture_submissions(client_capture_id,source_document_id,sha256,channel)
                        VALUES ('generated-device',?,?,'web')""", (doc, "f" * 64))
        for i in range(50):
            repo_documents.insert_source_document(conn, kind="other", original_name=f"newer-{i}",
                storage_ref=f"newer-{i}", sha256=f"{i:064x}", mime_type="text/plain")
    assert f'data-server-document-id="{doc}"' not in client.get("/processing").text
    second = client.get("/processing?page=2").text
    match = re.search(r'hx-get="([^"]+)"', row(second, doc))
    assert match
    poll = unescape(match[1])
    assert "Processing…" in client.get(poll).text
    with engine.write_tx(app_env) as conn:
        repo_documents.set_status(conn, doc, "needs_review")
    updated = client.get(poll).text
    match = re.search(r'href="([^"]+)"', updated)
    assert match
    url = unescape(match[1])
    assert url == handoff(client.get("/processing?page=2").text, doc)
    device_status = f"/processing/{doc}/status?capture_id=generated-device"
    assert url in client.get(device_status).text
    assert "File no longer available" in client.get(device_status + "-unknown").text
    review = client.get(url)
    assert f'action="/review/{extraction}/approve"' in review.text
    assert f'data-server-document-id="{doc}"' in client.get(back_link(review.text)).text
    with engine.write_tx(app_env) as conn:
        repo_documents.set_status(conn, doc, "processed")
    assert client.get(url).status_code == 409
    assert "Processed" in client.get(poll).text and "Review receipt" not in client.get(poll).text


@pytest.mark.parametrize("device", [False, True], ids=["server", "device"])
def test_return_resolves_current_page_and_original_incarnation(app_env, device):
    client = TestClient(create_app())
    with engine.write_tx(app_env) as conn:
        doc, _ = receipt(conn, "receipt.png", "a" * 64)
        conn.execute("""INSERT INTO capture_submissions(client_capture_id,source_document_id,sha256,channel)
                        VALUES ('generated-device',?,?,'web')""", (doc, "a" * 64))
        for i in range(50):
            repo_documents.insert_source_document(conn, kind="other", original_name="receipt.png",
                storage_ref=f"gen-{i}", sha256=f"{i:064x}", mime_type="text/plain")
    if device:
        fragment = client.get(f"/processing/{doc}/status?capture_id=generated-device").text
        match = re.search(r'href="([^"]+)"', fragment)
        assert match
        open_link = unescape(match[1])
    else:
        open_link = handoff(client.get("/processing?page=2").text, doc)
    back = back_link(client.get(open_link).text)
    anchor = urlsplit(back).fragment

    def exact(page):
        html = client.get(back).text
        assert f'Page {page}</span>' in html
        assert f'id="{anchor}" tabindex="-1" data-server-document-id="{doc}"' in html

    exact(2)
    with engine.write_tx(app_env) as conn:
        newer = conn.execute("SELECT max(id) FROM source_documents").fetchone()[0]
        repo_documents.set_status(conn, newer, "processed")
    exact(1)
    with engine.write_tx(app_env) as conn:
        repo_documents.set_status(conn, newer, "staged")
        repo_documents.set_status(conn, doc, "processed")
    exact(2)  # Completed originals are still on the server list.
    with engine.write_tx(app_env) as conn:
        conn.execute("DELETE FROM capture_submissions WHERE source_document_id=?", (doc,))
        conn.execute("DELETE FROM ingest_extractions WHERE source_document_id=?", (doc,))
        conn.execute("DELETE FROM source_documents WHERE id=?", (doc,))
    for replacement in [False, True]:
        if replacement:
            with engine.write_tx(app_env) as conn:
                conn.execute("""INSERT INTO source_documents(id,kind,original_name,storage_ref,sha256,mime_type)
                                VALUES (?,'receipt','receipt.png','other',?,'image/png')""", (doc, "b" * 64))
        html = client.get(back).text
        assert f'id="{anchor}" tabindex="-1"' in html
        assert "This file is no longer in Processing." in html
        assert f'id="{anchor}" tabindex="-1" data-server-document-id=' not in html


def test_same_name_summaries_identify_files_before_open(app_env):
    client = TestClient(create_app())
    with engine.write_tx(app_env) as conn:
        docs = []
        for i, merchant in enumerate(["Generated <North>", "Generated South", "Generated South", ""]):
            doc, ext = receipt(conn, "receipt.png", f"{i:064x}", merchant=merchant)
            saved = repo_documents.get_document(conn, doc)
            assert saved is not None
            docs.append((doc, merchant, f'Saved {saved["created_at"]} UTC'))
            conn.execute("""UPDATE ingest_extractions SET extracted_json=json_set(extracted_json,
                         '$.line_items', json('[{"description":"private-line-item"}]')) WHERE id=?""", (ext,))
            conn.execute("""INSERT INTO capture_submissions(client_capture_id,source_document_id,sha256,channel)
                            VALUES (?,?,?,'web')""", (f"generated-{i}", doc, f"{i:064x}"))
    listing = client.get("/processing").text
    for i, (doc, merchant, saved_at) in enumerate(docs):
        for card in [row(listing, doc), client.get(f"/processing/{doc}/status?capture_id=generated-{i}").text]:
            visible = unescape(re.sub(r"<[^>]+>", " ", card))
            action = re.search(r'aria-label="([^"]+)"', card)
            assert action
            label = unescape(action[1])
            assert merchant in visible and merchant in label
            assert saved_at in visible and saved_at in label
            assert f"File #{doc}" in visible and f"File #{doc}" in label
            assert "receipt.png" in label and "Review receipt" in label
            assert "private-line-item" not in card and "<North>" not in card


def test_resolved_latest_extraction_does_not_resurrect_an_older_pending_one(app_env):
    client = TestClient(create_app())
    with engine.write_tx(app_env) as conn:
        doc, _ = receipt(conn, "changed.txt", "c" * 64)
    url = handoff(client.get("/processing").text, doc)
    with engine.write_tx(app_env) as conn:
        repo_documents.insert_extraction(conn, source_document_id=doc, doc_kind="receipt",
            extracted_json="{}", confidence=.8, external_id="", proposed_account_id=None,
            proposed_category_id=None, review_status="rejected")
    assert "No review available" in row(client.get("/processing").text, doc)
    assert client.get(url).status_code == 409


def test_superseded_preview_does_not_switch_to_another_attempt(app_env):
    client = TestClient(create_app())
    raw = b"date,description,amount,currency,pending,fitid\n2026-06-10,Example,-10.00,CAD,posted,id-1\n"
    first = _preview(client, raw)
    with engine.read_conn(app_env) as conn:
        doc = conn.execute("SELECT source_document_id FROM structured_statement_imports").fetchone()[0]
    url = handoff(client.get("/processing").text, doc)
    second = _preview(client, raw, extra={"account_id": "2"})
    assert first.headers["location"] != second.headers["location"]
    stale = client.get(url)
    assert stale.status_code == 409 and 'method="post"' not in stale.text
    current = client.get(handoff(client.get("/processing").text, doc))
    assert current.status_code == 200 and second.headers["location"] + "/confirm" in current.text


def test_read_only_processing_keeps_failed_file_status_without_retry(app_env, monkeypatch):
    from app.config import get_settings

    with engine.write_tx(app_env) as conn:
        doc = repo_documents.insert_source_document(conn, kind="receipt", original_name="failed.txt",
            storage_ref="failed", sha256="e" * 64, mime_type="text/plain")
        repo_documents.record_extraction_failure(conn, doc, reason="generated", attempts=1)
    monkeypatch.setenv("READ_ONLY", "true")
    get_settings.cache_clear()
    failed = row(TestClient(create_app()).get("/processing").text, doc)
    assert "Couldn't read this file" in failed
    assert "Try again" not in failed and "href=" not in failed
