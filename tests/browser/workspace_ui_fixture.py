"""Generated canonical UI fixture. No lifespan, worker, credentials or providers."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import socket
from pathlib import Path

import fitz
from fastapi import FastAPI


def generated_workspace(root: Path) -> FastAPI:
    root.mkdir(parents=True, exist_ok=True)
    os.environ.update(DB_PATH=str(root / "workspace.sqlite"), DATA_DIR=str(root),
                      STRICT_LOCAL_MODE="true")
    from app.config import Settings, get_settings

    # Do not even read a repository .env; only these generated settings exist.
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()
    from app.db import (engine, migrate, repo_actions, repo_documents,
                        repo_import_runs, repo_statement_reviews, repo_statements)
    from app.ingest.schemas import ExtractedStatement, StatementRow

    migrate.seed_sample(str(root / "workspace.sqlite"))
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Generated statement - June 2026")
    raw = pdf.tobytes()
    pdf.close()
    (root / "generated.pdf").write_bytes(raw)
    parsed = ExtractedStatement(
        institution="Generated Credit Union", account_hint="Checking",
        account_last4="4242", currency="CAD", statement_period="2026-06",
        period_start_on="2026-06-01", period_end_on="2026-06-30",
        statement_issued_on="2026-07-01", opening_balance_cents=10000,
        closing_balance_cents=8766, declared_page_count=1, declared_row_count=1,
        observed_page_count=1, extracted_page_count=1, confidence=.96,
        field_confidence={key: .96 for key in (
            "period_start_on", "period_end_on", "statement_issued_on",
            "opening_balance_cents", "closing_balance_cents", "currency",
            "account_fingerprint", "zero_activity")},
        rows=[StatementRow(posted_on="2026-06-12", description="Generated market",
                           amount_cents=-1234, page_number=1,
                           field_confidence={"posted_on": .96, "description": .96,
                                             "amount_cents": .96})],
    )
    with engine.write_tx(root / "workspace.sqlite") as conn:
        for i in range(64):
            amount = -1234 if i else -9007199254740991
            description = ("Generated unusually long evidence merchant " * 4 if i == 1
                           else f"Generated market {i:03}")
            txn = conn.execute(
                """INSERT INTO transactions(account_id, posted_on, description,
                   counterparty, amount_cents, source, external_id, flow_kind)
                   VALUES (1, '2026-06-12', ?, 'Generated counterparty', ?,
                           'sample', ?, 'purchase')""",
                (description, amount, f"workspace-ui-{i}"),
            ).lastrowid
            conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,?)", (txn, amount))
        unknown = conn.execute(
            """INSERT INTO transactions(account_id,posted_on,description,amount_cents,
               source,external_id,flow_kind) VALUES (1,'2026-06-13',
               'Generated movement requiring review',-456,'sample','workspace-unknown','unknown')"""
        ).lastrowid
        conn.execute("INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,-456)", (unknown,))
        conn.execute("""INSERT INTO goals(name,kind,target_cents,start_month,target_month,
                     monthly_contribution_cents,linked_transaction_id)
                     VALUES ('Generated rainy day','savings_target',100000,'2026-01','2026-12',10000,3)""")
        run = repo_import_runs.create(conn, channel="web", label="Generated statement batch")
        doc = repo_documents.insert_source_document(
            conn, kind="statement", original_name="generated-statement.pdf",
            storage_ref="generated.pdf", sha256=hashlib.sha256(raw).hexdigest(),
            mime_type="application/pdf", status="needs_review",
        )
        conn.execute("UPDATE source_documents SET import_run_id=? WHERE id=?", (run, doc))
        extraction = repo_documents.insert_extraction(
            conn, source_document_id=doc, doc_kind="statement",
            extracted_json=parsed.model_dump_json(), confidence=.96, external_id="",
            proposed_account_id=1, proposed_category_id=None, review_status="pending",
        )
        envelope = repo_statement_reviews.create_from_extraction(
            conn, source_document_id=doc, extraction_id=extraction, account_id=1,
            parsed=parsed, raw=raw, actor="fixture:generated-ui",
        )
        repo_statements.stage_lines(
            conn, source_document_id=doc, account_id=1, parsed=parsed,
            row_anchor_ids=repo_statement_reviews.row_anchor_ids(parsed, envelope.page_anchor_ids),
        )
        activity_statement = conn.execute('SELECT id FROM statement_lines WHERE source_document_id=?', (doc,)).fetchone()[0]
        repo_statement_reviews.record_row_evidence(
            conn, review_id=int(envelope.review["id"]), extraction_id=extraction,
            parsed=parsed, account_id=1, anchors=envelope.page_anchor_ids,
        )
        proposal = repo_actions.enqueue_proposal(
            conn, kind="recategorization", payload={"transaction_id": 3, "to_category_id": 5},
            evidence={"transaction_ids": [3], "category_ids": [4, 5]}, confidence=.8,
            rationale="Generated category proposal",
        )
    from app.web.app import create_app

    app = create_app()
    from datetime import date
    from app.web.routes import dashboard

    class FixtureDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 6, 15)

    dashboard.date = FixtureDate
    # Uvicorn runs with lifespan=off: no background work or model warm-up.
    @app.get('/__fixture')
    def manifest():
        return {"statement": doc, "activityStatement": activity_statement, "run": run, "proposal": proposal,
                "routes": ['/', '/activity', '/upload', '/insights?month=2026-06',
                           '/goals?month=2026-06', '/chat', '/processing', '/statements?month=2026-06',
                           '/actions', '/close?month=2026-06', '/recon?month=2026-06',
                           '/review', '/backlog', '/categories', '/manage', '/txn/new',
                           '/txn/3/edit', '/goals/1/edit?month=2026-06',
                           '/goals/close?month=2026-06', '/review/import',
                           f'/review/statement/{doc}', f'/review/pdf/{doc}',
                           f'/imports/runs/{run}', f'/actions/{proposal}/audit']}

    # Refuse any accidental provider/model connection even if a route changes.
    original_connect = socket.socket.connect

    def local_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            try:
                allowed = ipaddress.ip_address(address[0]).is_loopback
            except ValueError:
                allowed = address[0] == 'localhost'
            if not allowed:
                raise RuntimeError('Generated UI acceptance forbids external connections')
        return original_connect(sock, address)

    socket.socket.connect = local_connect
    return app


def generated_transaction_first_workspace(root: Path) -> FastAPI:
    app = generated_workspace(root)
    from app.db import engine, repo_activity, repo_documents, repo_statements
    from app.ingest.schemas import ExtractedStatement, StatementRow

    with engine.write_tx(root / 'workspace.sqlite') as conn:
        txn = conn.execute("""INSERT INTO transactions(account_id, posted_on, description, amount_cents,
             source, external_id, flow_kind) VALUES (1,'2026-07-06','Generated recognized purchase',-4000,
             'manual','generated-activity-browser','purchase')""").lastrowid
        conn.execute('INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,-4000)', (txn,))
        doc = repo_documents.insert_source_document(conn, kind='statement', original_name='generated-activity.csv',
            storage_ref='generated-activity.csv', sha256='b' * 64, mime_type='text/csv')
        repo_statements.stage_lines(conn, source_document_id=doc, account_id=3, parsed=ExtractedStatement(
            currency='CAD', statement_period='2026-07', rows=[StatementRow(posted_on='2026-07-07',
            description='POS PURCHASE Generated market', amount_cents=-2500)]))
        row = next(row for row in repo_activity.query(conn, month='2026-07', home_currency='CAD')['rows']
                   if row['activity_id'] == f'ledger:{txn}')
        repo_activity.review(conn, activity_id=row['activity_id'], revision=row['revision'], month='2026-07',
            expected_event_id=0, action='recognize', operation_key='generated:browser:recognize',
            actor='fixture', home_currency='CAD')
    _stage_transaction_first_plaid(root)
    return app


def _stage_transaction_first_plaid(root: Path) -> None:
    import json
    import secrets
    import httpx

    from app.banking.service import BankingService, CONSENT_VERSION
    from app.db import engine

    # A provisional Activity marker, not the verified POS PURCHASE used by intake.
    def provider(request):
        assert request.url.path == '/transactions/sync'
        return httpx.Response(200, json={'added': [{
            'transaction_id': 'generated-browser-purchase', 'account_id': 'generated-browser-account',
            'date': '2026-08-12', 'amount': '17.25', 'iso_currency_code': 'CAD', 'pending': False,
            'merchant_name': 'Generated cafe', 'name': 'POINT OF SALE Generated private merchant descriptor',
        }], 'modified': [], 'removed': [], 'next_cursor': 'generated-browser-cursor', 'has_more': False})

    # macOS's /var alias is not an admissible ancestor for the private store.
    # Canonicalize the test caller, not the service's production guard.
    root = root.resolve(strict=True)
    credentials = root / 'credentials.json'
    credentials.write_text(json.dumps({'client_id': secrets.token_hex(12), 'secret': secrets.token_hex(24)}))
    credentials.chmod(0o600)
    db = root / 'workspace.sqlite'
    service = BankingService(db_path=db, private_dir=root / 'private', credentials_file=credentials,
        origin='http://banking.example.invalid', completion_uri='http://banking.example.invalid/connections',
        enabled=lambda: True, strict_local=lambda: False, read_only=lambda: False, home_currency='CAD',
        transport=httpx.MockTransport(provider))
    with engine.write_tx(db) as conn:
        member = conn.execute("""INSERT INTO household_members(name,slug,source,is_active,name_required)
            VALUES ('Generated Activity owner','generated-activity-owner','manual',1,0)""").lastrowid
        account = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Generated Plaid-only card','credit','CAD')").lastrowid
    service.consent(member, granted=True, version=CONSENT_VERSION)
    ref = service.store.put('generated-access-' + secrets.token_hex(12))
    with engine.write_tx(db) as conn:
        connection = conn.execute("""INSERT INTO bank_connections(member_id,item_id,token_ref,consent_version,state)
            VALUES (?,'generated-browser-item',?,?,'active')""", (member, ref, CONSENT_VERSION)).lastrowid
        conn.execute("""INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
            VALUES (?,'generated-browser-account','Generated feed','CAD','credit')""", (connection,))
    service.bind(connection, 'generated-browser-account', account_id=account, included=True, ownership='shared',
                 role='primary', expected_revision=0)
    assert service.sync(connection)['observations'] == 1


def generated_home_workspace(root: Path) -> FastAPI:
    """Gate already-rendered March responses in the isolated Home browser task."""
    import asyncio

    app = generated_workspace(root)
    hold = root / 'hold-march'
    receipts = root / 'march-gets'

    @app.middleware('http')
    async def observe_month(request, call_next):
        response = await call_next(request)
        if (request.method == 'GET' and request.url.path == '/'
                and request.url.query == 'month=2026-03' and response.status_code == 200):
            with receipts.open('a') as receipt:
                receipt.write('GET March\n')
            async with asyncio.timeout(15):
                while hold.exists():
                    await asyncio.sleep(.01)
        return response

    return app
