"""Current, authorized posting candidates. Never rescan unadmitted historical rows."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from sqlite3 import Connection

from ..accounting.contract import currency_review_reason
from ..banking.client import BankingError
from ..banking.service import CONSENT_VERSION
from ..db import repo_period_policy
from .posting_rules import Meaning, classify


class Hold(Exception):
    """A stable, content-free reason why this effect cannot be applied."""


@dataclass(frozen=True)
class Event:
    source: str
    id: int
    incarnation: str
    revision: int
    account_id: int
    posted_on: str
    currency: str
    amount_cents: int
    description: str
    merchant: str
    role: str
    origin: int
    binding_id: int | None
    external_id: str
    meaning: Meaning
    reference: str
    card: str
    predecessor: str


def admit_statement(conn: Connection, document_id: int) -> None:
    conn.execute("""INSERT INTO statement_intake(incarnation,line_revision,review_revision,link_id)
        SELECT i.incarnation,l.review_revision,r.revision,d.id FROM statement_lines l
        JOIN activity_subject_incarnations i ON i.statement_line_id=l.id
        JOIN statement_reviews r ON r.source_document_id=l.source_document_id
        JOIN statement_expectation_documents d ON d.source_document_id=l.source_document_id
        WHERE l.source_document_id=? AND l.review_disposition='active' AND d.status='active'
        AND r.review_state='approved' AND l.match_status='unmatched'
        AND NOT EXISTS (SELECT 1 FROM statement_intake old WHERE old.incarnation=i.incarnation
            AND old.line_revision=l.review_revision AND old.review_revision=r.revision)""", (document_id,))


def statements(conn: Connection):
    return conn.execute("""SELECT 'statement' source,l.id,i.incarnation,l.review_revision revision,
        l.account_id,l.posted_on,l.currency,l.amount_cents,l.posting_description description,'' merchant,
        'primary' role,l.source_document_id origin,NULL binding_id,l.row_hash external_id,
        json_extract(l.locator_json,'$.code') code, '' reference_hash,
        json_extract(l.locator_json,'$.card_last4') card, '' predecessor,
        l.is_pending pending,ac.currency account_currency,ac.is_active,ac.kind account_kind,
        CASE WHEN l.anchor_review_id IS NOT r.id OR l.source_sha256 IS NOT doc.sha256 THEN 'missing_anchor'
             WHEN l.locator_kind='page' AND l.is_pending=0 AND NOT EXISTS (
                SELECT 1 FROM statement_field_evidence p WHERE p.statement_review_id=r.id
                AND p.statement_line_id=l.id AND p.field_name='is_pending' AND p.source_anchor_id=l.source_anchor_id
                AND p.extraction_id=r.extraction_id AND p.origin='extractor' AND p.original_value_json='false'
             ) THEN 'unverified_status'
             WHEN json_extract(l.locator_json,'$.adapter') IN ('mapped_csv','ofx_xml','ofx_sgml')
              AND l.is_pending=0 AND json_extract(l.locator_json,'$.posted') IS NOT 1 THEN 'unverified_status'
             WHEN json_extract(l.locator_json,'$.memo_only')=1 THEN 'unverified_description'
             WHEN l.posted_on NOT BETWEEN r.period_start_on AND r.period_end_on THEN 'outside_period'
             WHEN r.account_id<>l.account_id OR r.currency<>l.currency OR e.account_id<>l.account_id
                OR e.period_month<>r.period_month THEN 'statement_mismatch'
             WHEN l.flow_kind<>'unknown' THEN 'prior_decision' END blocker
        FROM statement_intake q JOIN activity_subject_incarnations i ON i.incarnation=q.incarnation
        JOIN v_intake_lines l ON l.id=i.statement_line_id AND l.review_revision=q.line_revision
        JOIN accounts ac ON ac.id=l.account_id JOIN source_documents doc ON doc.id=l.source_document_id
        JOIN statement_reviews r ON r.source_document_id=l.source_document_id AND r.revision=q.review_revision
        JOIN statement_expectation_documents d ON d.id=q.link_id AND d.source_document_id=l.source_document_id
        JOIN account_statement_expectations e ON e.id=d.expectation_id
        WHERE d.status='active' AND r.review_state='approved' AND l.review_disposition='active'
        AND e.requirement_state='required' AND e.lifecycle_state='reviewed'
        AND l.match_status IN ('unmatched','needs_review') AND l.matched_transaction_id IS NULL
        ORDER BY l.id""").fetchall()


def bank_rows(conn: Connection, connection_id: int | None):
    return conn.execute("""SELECT 'bank' source,s.id,i.incarnation,o.id revision,b.account_id,
        o.posted_on,o.currency,o.amount_cents,o.description,o.merchant,b.role,o.connection_id origin,
        b.id binding_id,'subject:'||s.id external_id,f.source_code code,f.reference_hash,'' card,
        o.pending_predecessor predecessor,o.pending,ac.currency account_currency,ac.is_active,ac.kind account_kind,
        c.member_id,f.consent_id,c.consent_version,
        CASE WHEN c.state<>'active' THEN 'access_interrupted'
             WHEN ba.id IS NULL OR b.id IS NULL THEN 'mapping_needed'
             WHEN b.included<>1 THEN 'excluded'
             WHEN ba.currency<>o.currency THEN 'currency_review'
             WHEN EXISTS (SELECT 1 FROM bank_associations a WHERE a.subject_id=s.id)
               OR EXISTS (SELECT 1 FROM bank_exclusions x WHERE x.subject_id=s.id) THEN 'prior_decision'
             WHEN o.pending_predecessor IS NOT NULL AND EXISTS (
                 SELECT 1 FROM bank_subjects p JOIN bank_associations a ON a.subject_id=p.id
                 WHERE p.connection_id=s.connection_id AND p.provider_transaction_id=o.pending_predecessor
             ) THEN 'predecessor_booked'
             WHEN o.pending=0 AND EXISTS (
                 SELECT 1 FROM bank_observations other
                 WHERE other.connection_id=o.connection_id AND other.pending_predecessor IN
                       (o.pending_predecessor,s.provider_transaction_id)
                   AND other.provider_transaction_id<>s.provider_transaction_id AND other.pending=0
                   AND other.kind<>'removed' AND (
                       EXISTS (SELECT 1 FROM bank_subjects k WHERE k.observation_id=other.id) OR
                       EXISTS (SELECT 1 FROM bank_associations a WHERE a.observation_id=other.id))
             ) THEN 'competing_replacement' END blocker
        FROM bank_subjects s JOIN bank_observations o ON o.id=s.observation_id AND s.connection_id=o.connection_id
        JOIN bank_posting_facts f ON f.observation_id=o.id
        JOIN activity_subject_incarnations i ON i.bank_subject_id=s.id
        JOIN bank_connections c ON c.id=s.connection_id
        LEFT JOIN bank_accounts ba ON ba.connection_id=s.connection_id AND ba.provider_account_id=o.provider_account_id
        LEFT JOIN v_bank_bindings b ON b.bank_account_id=ba.id LEFT JOIN accounts ac ON ac.id=b.account_id
        WHERE o.kind<>'removed' AND (? IS NULL OR c.id=?)
        AND NOT EXISTS (SELECT 1 FROM v_bank_associations h WHERE h.subject_id=s.id)
        AND NOT EXISTS (SELECT 1 FROM bank_exclusions x WHERE x.subject_id=s.id AND x.observation_id=o.id)
        ORDER BY s.id""", (connection_id,connection_id)).fetchall()


def validate(conn: Connection, row, home_currency: str, service) -> Event:
    if row['blocker']:
        raise Hold(row['blocker'])
    if row['pending']:
        raise Hold('pending')
    if not row['is_active'] or row['account_kind']=='investment':
        raise Hold('account_out_of_scope')
    if row['currency'] != row['account_currency'] or currency_review_reason(row['currency'], home_currency):
        raise Hold('currency_review')
    if row['source']=='bank':
        if service is None or row['consent_version'] != CONSENT_VERSION:
            raise Hold('access_interrupted')
        try:
            service._check_consent(conn, row['member_id'], row['consent_id'])
        except BankingError as exc:
            raise Hold('access_interrupted') from exc
    try:
        if date.fromisoformat(row['posted_on']).isoformat()!=row['posted_on']:
            raise ValueError
    except (TypeError,ValueError) as exc:
        raise Hold('invalid_date') from exc
    if row['posted_on'] > date.today().isoformat():
        raise Hold('future_date')
    amount = row['amount_cents']
    if type(amount) is not int or not 0 < abs(amount) <= 9_000_000_000_000_000:
        raise Hold('invalid_amount')
    repo_period_policy.guard_months(conn, [row['posted_on'][:7]])
    meaning = classify(row['description'], amount, code=row['code'] or '')
    if meaning.reference and row['reference_hash'] and row['reference_hash'] != meaning.reference:
        raise Hold('conflicting_reference')
    return Event(row['source'], row['id'], row['incarnation'], row['revision'], row['account_id'],
                 row['posted_on'], row['currency'], amount, row['description'], row['merchant'],
                 row['role'], row['origin'], row['binding_id'], row['external_id'], meaning,
                 row['reference_hash'] or meaning.reference, row['card'] or '', row['predecessor'] or '')
