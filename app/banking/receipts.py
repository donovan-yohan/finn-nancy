"""Keep all possible duplicates visible, even when attachment is unavailable."""
import json
from datetime import date, timedelta
from typing import NamedTuple

from ..actions.category_state import state_digest
from ..api.command_json import decode_command
from ..db import repo_period_policy
from ..reconcile.feed import receipt_candidates


def attachment_terms(raw: str) -> tuple[int, str, str] | None:
    # The evidence trigger reads the original JSON, not the model's coerced total.
    try:
        data = decode_command(raw)
        cents, day, currency = data['total_cents'], data['purchased_on'], data['currency']
        if type(cents) is not int or not 0 < cents < 2**63:
            return None
        center = date.fromisoformat(day)
        if center.isoformat() != day or not date.min + timedelta(days=7) <= center <= date.max - timedelta(days=7):
            return None
    except (KeyError, ValueError, TypeError, RecursionError):
        return None
    return -cents, day, currency


def receipt_selection(conn, extraction, *, for_attachment: bool = True) -> tuple[str, str] | None:
    """Use the same current extraction and pinned original as document review."""
    from ..db import repo_documents, views
    from ..web.processing import review_target

    doc = repo_documents.processing_document(conn, extraction['source_document_id'])
    if doc is None or doc['extraction_id'] != extraction['id']:
        return None
    target = review_target(doc)
    original = views.original_href(doc['id'], doc['sha256'])
    if not target or target.kind != 'receipt' or not original:
        return None
    if for_attachment and not attachment_terms(doc['extracted_json']):
        return None
    return target.key, original


class ReceiptComparison(NamedTuple):
    candidates: list[dict] | None = None
    candidate_revision: str | None = None


class StaleReceiptCandidates(ValueError):
    pass


def receipt_choices(conn, raw: str, home_currency: str, *, writable: bool) -> list[dict] | None:
    return receipt_comparison(conn, raw, home_currency, writable=writable).candidates


def receipt_comparison(conn, raw: str, home_currency: str, *, writable: bool,
                       receipt_token: str | None = None) -> ReceiptComparison:
    # None means comparison unavailable. An empty list means the comparison ran.
    terms = attachment_terms(raw)
    if not terms or terms[2] != home_currency:
        return ReceiptComparison()
    amount, day, currency = terms
    candidates = receipt_candidates(conn, amount_cents=amount, posted_on=day, home_currency=home_currency)
    choices = []
    for row in candidates:
        try:
            repo_period_policy.guard_transaction_write(conn, row['id'], extra_month=day[:7])
        except repo_period_policy.PeriodPolicyError:
            locked = True
        else:
            locked = False
        choice = {key: row[key] for key in ('id', 'account_id', 'posted_on', 'amount_cents', 'description',
                                            'counterparty', 'source', 'recon_status', 'flow_kind')}
        choices.append({**choice, 'period_locked': locked,
                        'can_attach': writable and not locked and bool(row['attachment_target'])})
    # A statement can be unmatched and matched again without editing the receipt
    # transaction. Pin the supporting line lifetimes as well as the ledger rows.
    revision = None
    if writable and receipt_token and choices:
        lifetimes = [(row['incarnation'], row['revision']) for row in candidates]
        statement_only = [row['id'] for row in candidates if not row['attachment_target']]
        if statement_only:
            lifetimes.extend(tuple(line) for line in conn.execute('''SELECT life.incarnation, life.revision
                FROM json_each(?) ids LEFT JOIN statement_lines l ON l.matched_transaction_id=ids.value
                LEFT JOIN activity_subject_incarnations life ON life.statement_line_id=l.id
                ORDER BY ids.key, l.id''', (json.dumps(statement_only),)))
        if not all(incarnation for incarnation, _ in lifetimes):
            return ReceiptComparison(choices)
        revision = state_digest({
            'receipt_token': receipt_token, 'amount_cents': amount, 'day': day, 'currency': currency,
            'choices': choices, 'lifetimes': lifetimes,
        })
    return ReceiptComparison(choices, revision)
