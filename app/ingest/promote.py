"""Turn an extracted receipt into a signed ledger transaction (+ split).

Sign convention: receipts are expenses -> negative amount. Reports read splits, so
we always write a correctly-signed split. Idempotent via UNIQUE(source, external_id).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

from ..accounting.contract import FlowKind, currency_review_reason
from ..banking.receipts import attachment_terms
from ..config import get_settings
from ..db import (
    repo_actions,
    repo_documents,
    repo_embeddings,
    repo_ledger,
    repo_merchant_knowledge,
)
from ..db.repo_merchant_knowledge import Evidence
from ..reconcile import receipt_posting
from ..reconcile.descriptor_normalization import DescriptorNormalizationError
from .classify import resolve_category
from .schemas import ExtractedReceipt


def _valid_date(value: str) -> str:
    try:
        return dt.date.fromisoformat((value or "").strip()).isoformat()
    except ValueError:
        return dt.date.today().isoformat()


def promote_receipt(conn: sqlite3.Connection, *, source_document_id: int, sha256: str,
                    receipt: ExtractedReceipt, extraction_id: int,
                    account_id: int | None = None,
                    human_review: bool = False,
                    acknowledge_separate_purchase: bool = False,
                    separate_purchase_reason: str = '',
                    candidate_revision: str | None = None) -> dict:
    settings = get_settings()
    currency_reason = currency_review_reason(receipt.currency, settings.home_currency)
    if currency_reason is not None:
        raise ValueError(f"{currency_reason}: receipt promotion blocked")
    external_id = "rcpt:" + sha256[:16]
    amount = -abs(int(receipt.total_cents or 0))  # expense -> negative
    if conn.execute('''SELECT 1 FROM ingest_extractions e JOIN source_documents d ON d.id=e.source_document_id
            WHERE d.id=? AND d.sha256=? AND d.kind='receipt' AND e.doc_kind='receipt'
            AND e.transaction_id IS NOT NULL LIMIT 1''', (source_document_id, sha256)).fetchone():
        return {'status': 'duplicate', 'external_id': external_id}
    explicit_account = account_id
    mapped_account = receipt_posting.receipt_account(conn, receipt, explicit_account)
    # Receipt account hints are not bank-account identity. Across-account equal
    # amounts stay in review even when the default account would hide a match.
    posted_on = _valid_date(receipt.purchased_on)
    original_extraction = None
    day = None
    unlisted = False
    if acknowledge_separate_purchase is not False:
        if (acknowledge_separate_purchase is not True or human_review is not True
                or account_id is None or not isinstance(separate_purchase_reason, str)
                or not 1 <= len(separate_purchase_reason.strip()) <= 500):
            raise ValueError('separate_purchase_review_required')
        original_extraction = conn.execute('''SELECT e.* FROM ingest_extractions e
            JOIN source_documents d ON d.id=e.source_document_id
            WHERE e.id=? AND e.source_document_id=? AND e.doc_kind='receipt'
            AND d.kind='receipt' AND d.sha256=? AND e.review_status='pending'
            AND e.transaction_id IS NULL''', (extraction_id, source_document_id, sha256)).fetchone()
        if original_extraction is None:
            raise ValueError('separate_purchase_review_required')
        original_receipt = ExtractedReceipt.model_validate_json(original_extraction['extracted_json'])
        from ..db import repo_period_policy
        repo_period_policy.guard_months(conn, [
            repo_period_policy.month_for_date(original_receipt.purchased_on),
            repo_period_policy.month_for_date(receipt.purchased_on),
        ])
        from ..banking.receipts import StaleReceiptCandidates, receipt_comparison, receipt_selection
        selection = receipt_selection(conn, original_extraction, for_attachment=False)
        comparison = receipt_comparison(conn, receipt.model_dump_json(), settings.home_currency,
                                        writable=True, receipt_token=selection[0] if selection else None)
        if not comparison.candidate_revision or comparison.candidate_revision != candidate_revision:
            raise StaleReceiptCandidates('Check possible matches again for this total and date before confirming a separate purchase.')
        candidates = comparison.candidates or []
    else:
        from ..reconcile.feed import receipt_candidates
        terms = attachment_terms(receipt.model_dump_json())
        day = terms[1] if terms and (human_review or 'purchased_on' not in receipt.unreadable_fields) else None
        candidates = receipt_candidates(conn, amount_cents=amount, posted_on=day,
                                        home_currency=settings.home_currency) if day else []
        unlisted = receipt_posting.unlisted_overlap(conn, amount=amount, currency=settings.home_currency, day=day)
    if (candidates or unlisted) and acknowledge_separate_purchase is not True:
        current = conn.execute('''SELECT e.review_status, d.status AS document_status FROM ingest_extractions e
            JOIN source_documents d ON d.id=e.source_document_id
            WHERE e.id=? AND d.id=? AND d.sha256=? AND d.kind='receipt' AND e.doc_kind='receipt'
            AND d.status<>'archived' AND e.transaction_id IS NULL AND e.review_status IN ('auto','pending')
            AND e.id=(SELECT MAX(id) FROM ingest_extractions WHERE source_document_id=d.id)''',
            (extraction_id, source_document_id, sha256)).fetchone()
        if current is None:
            raise ValueError('receipt_not_current')
        conn.execute("UPDATE ingest_extractions SET review_status='pending' WHERE id=?", (extraction_id,))
        repo_documents.set_status(conn, source_document_id, 'needs_review')
        if (len(candidates) == 1 and not unlisted and not human_review and not settings.read_only
                and current['review_status'] == 'auto' and current['document_status'] == 'staged'):
            attached = receipt_posting.attach_purchase(
                conn, extraction_id=extraction_id, receipt=receipt, target=candidates[0],
                account_id=mapped_account, home_currency=settings.home_currency)
            if attached:
                return attached
        return {'status': 'needs_review',
                'reason': 'bank_feed_receipt_candidate' if day else 'invalid_receipt_date',
                'extraction_id': extraction_id,
                'candidate_transaction_ids': [r['id'] for r in candidates]}
    account_id = (
        int(account_id)
        if account_id is not None
        else mapped_account or repo_ledger.ensure_default_account(conn)
    )
    account = conn.execute("SELECT currency FROM accounts WHERE id=?", (account_id,)).fetchone()
    account_currency_reason = currency_review_reason(
        account["currency"] if account is not None else None,
        settings.home_currency,
    )
    if account_currency_reason is not None:
        raise ValueError(f"{account_currency_reason}: receipt account promotion blocked")
    category_plan = resolve_category(conn, receipt, account_id=account_id)

    txn_id = repo_ledger.insert_transaction(
        conn,
        account_id=account_id,
        posted_on=posted_on,
        description=(receipt.merchant or "receipt"),
        counterparty=(receipt.merchant or ""),
        amount_cents=amount,
        source="receipt",
        external_id=external_id,
        source_document_id=source_document_id,
        source_confidence=float(receipt.confidence or 0.0),
        flow_kind=FlowKind.PURCHASE,
    )
    if txn_id is None:
        return {"status": "duplicate", "external_id": external_id}

    split_id = repo_ledger.insert_split(
        conn,
        transaction_id=txn_id,
        category_id=category_plan.ledger_category_id,
        amount_cents=amount,
        memo=(receipt.merchant or ""),
    )
    if original_extraction is not None:
        conn.execute('''INSERT INTO bank_receipt_decisions(extraction_id,source_document_id,
            transaction_id,decision,operation_key,actor,reason,original_json,reviewed_json,
            candidate_transaction_ids_json)
            VALUES (?,?,?,'separate_purchase',?,'operator:receipt-review',?,?,?,?)''',
            (extraction_id, source_document_id, txn_id,
             f'receipt:{extraction_id}:separate-purchase', separate_purchase_reason.strip(),
             original_extraction['extracted_json'], receipt.model_dump_json(),
             json.dumps([r['id'] for r in candidates])))
    # Only the supplied account survives as explicit evidence on a linked receipt.
    # Never endorse an extraction hint or the provisional ledger fallback.
    conn.execute('UPDATE ingest_extractions SET proposed_account_id=? WHERE id=?',
                 (explicit_account, extraction_id))
    repo_documents.link_extraction_txn(conn, extraction_id, txn_id, review_status="auto")

    proposal_id = None
    proposal_claim_id = None
    if (
        not human_review
        and category_plan.proposed_category_id is not None
    ):
        scope = repo_merchant_knowledge.scope_for(conn, account_id=account_id)
        actor_kind = (
            "model"
            if category_plan.proposal_source == "model_guess"
            else "system"
        )
        try:
            proposal_claim_id = repo_merchant_knowledge.propose_category(
                conn,
                descriptor=receipt.merchant,
                category_id=category_plan.proposed_category_id,
                scope=scope,
                operation_key=(
                    f"receipt:{txn_id}:category-proposal:"
                    f"{category_plan.proposed_category_id}"
                ),
                actor_kind=actor_kind,
                actor=(
                    "model:receipt-extractor"
                    if actor_kind == "model"
                    else "system:merchant-resolution"
                ),
                reason="receipt category requires human review",
                evidence=Evidence(
                    transaction_id=txn_id,
                    transaction_split_id=split_id,
                ),
                provenance_ref=f"extraction:{extraction_id}",
            )
        except DescriptorNormalizationError:
            proposal_claim_id = None
        proposal_id = repo_actions.enqueue_proposal(
            conn,
            kind="recategorization",
            payload={
                "transaction_id": txn_id,
                "to_category_id": category_plan.proposed_category_id,
            },
            evidence={
                "merchant_resolution_claim_id": proposal_claim_id,
                "trusted_claim_ids": list(category_plan.evidence_claim_ids),
                "source": category_plan.proposal_source,
            },
            confidence=(
                1.0
                if category_plan.proposal_source == "trusted_local_knowledge"
                else float(receipt.confidence or 0.0)
            ),
            rationale="Category suggestion requires operator approval.",
            agent_run_id=(
                "merchant-resolution"
                if category_plan.proposal_source == "trusted_local_knowledge"
                else "receipt-extractor"
            ),
        )

    repo_embeddings.enqueue_embed_transactions(conn)
    return {
        "status": "inserted",
        "transaction_id": txn_id,
        "split_id": split_id,
        "category_id": category_plan.ledger_category_id,
        "how": category_plan.method,
        "proposal_id": proposal_id,
        "proposal_claim_id": proposal_claim_id,
    }
