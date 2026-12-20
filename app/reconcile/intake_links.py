"""Settle unambiguous posted legs with exact references; never revive a revoked edge."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from sqlite3 import Connection

from ..accounting import flows
from ..db import repo_period_policy as periods
from .posting_rules import classify

_OFFSETS = {'refund': 'refund_of', 'reimbursement': 'reimbursement_for', 'reversal': 'reversal_of'}
_PAIR = {'internal_transfer', 'card_payment'}


@dataclass(frozen=True)
class Leg:
    id: int
    account: int
    kind: str
    flow: str
    amount: int
    date: str
    reference: str
    related: str
    eligible: bool


def _legs(conn: Connection, home_currency: str, *, pairs_only: bool = False):
    # Multiple accepted sources support a single leg. Do not pair from a stale
    # revision, a new guess about a historical entry, or contradictory evidence.
    rows = conn.execute("""SELECT s.*,t.flow_kind,t.account_id bound,t.amount_cents cents,
        a.kind,a.is_active,a.currency home,
        EXISTS(SELECT 1 FROM intake_events h WHERE h.transaction_incarnation=i.incarnation) admitted,
        (SELECT wrong FROM activity_review_events e WHERE e.incarnation=i.incarnation ORDER BY id DESC LIMIT 1) wrong
        FROM v_posting_sources s JOIN transactions t ON t.id=s.transaction_id
        JOIN accounts a ON a.id=t.account_id JOIN activity_subject_incarnations i ON i.transaction_id=t.id
        WHERE t.flow_kind IN ('internal_transfer','card_payment','refund','reimbursement','reversal','purchase','fee')
          AND (NOT ? OR t.flow_kind IN ('internal_transfer','card_payment'))
        ORDER BY s.transaction_id""", (pairs_only,))
    for txn, group in groupby(rows, key=lambda r: r['transaction_id']):
        records = list(group)
        head = records[0]
        references, related, dates = set(), set(), set()
        eligible = bool(head['is_active'] and head['admitted'] and not head['wrong'])
        for r in records:
            meaning = classify(r['description'], r['amount_cents'], code=r['source_code'] or '')
            references.update(filter(None, (r['reference_hash'], meaning.reference)))
            if meaning.related:
                related.add(meaning.related)
            dates.add(r['posted_on'])
            if (not r['is_current'] or r['bound'] != r['account_id'] or r['home'] != home_currency
                    or r['currency'] != home_currency or r['cents'] != r['amount_cents']
                    or meaning.flow != r['flow_kind']):
                eligible = False
        if len(references) > 1 or len(related) > 1 or len(dates) != 1:
            eligible = False
        for ref in references or {''}:
            yield Leg(txn, head['bound'], head['kind'], head['flow_kind'], head['cents'], head['posted_on'],
                      ref, next(iter(related), ''), eligible)


def _link(conn: Connection, kind: str, source: Leg, target: Leg) -> None:
    if not source.eligible or not target.eligible:
        return
    try:
        for leg in (source, target):
            periods.guard_transaction_write(conn, leg.id, extra_month=leg.date[:7])
        flows.create_relationship(conn, relationship_kind=kind, source_transaction_id=source.id,
                                  target_transaction_id=target.id, actor='system:intake',
                                  reason='Unique counterpart supported by explicit posting references')
    except ValueError:
        # Closed endpoints, caps, exclusive reversal and existing edges win.
        # The independent postings stay visible, without a relationship effect.
        return


def has_unsettled(conn: Connection) -> bool:
    """A period can reopen without delivering another bank or statement row."""
    return conn.execute("""SELECT 1 FROM transactions t
        JOIN activity_subject_incarnations i ON i.transaction_id=t.id
        WHERE t.flow_kind IN ('internal_transfer','card_payment','refund','reimbursement','reversal')
          AND EXISTS (SELECT 1 FROM intake_events e WHERE e.transaction_incarnation=i.incarnation)
          AND NOT EXISTS (SELECT 1 FROM transaction_relationships r
              WHERE (r.source_transaction_id=t.id AND r.relationship_kind<>'payment_for')
                 OR (r.target_transaction_id=t.id AND r.relationship_kind='transfer_pair'))
        LIMIT 1""").fetchone() is not None


def _unique_pairs(pairs):
    for legs in pairs.values():
        if len(legs) != 2 or not all(leg.eligible for leg in legs):
            continue
        debit, credit = sorted(legs, key=lambda leg: leg.amount)
        if debit.amount != -credit.amount or debit.account == credit.account:
            continue
        if debit.flow == 'card_payment' and (credit.kind != 'credit' or debit.kind == 'credit'):
            continue
        yield debit, credit


def disputed_pairs(conn: Connection, currency: str) -> dict[int, int]:
    """Return endpoint -> recorded pair when current evidence no longer proves it.

    Re-evaluate across months, including frozen ones. Do not revoke a recorded
    decision, choose between competing legs, or reinterpret an operator's pair.
    """
    active = {(row[0], row[1]): row[2] for row in conn.execute("""
        SELECT source_transaction_id,target_transaction_id,id FROM transaction_relationships
        WHERE relationship_kind='transfer_pair' AND created_by='system:intake' AND status='active'""")}
    if not active:
        return {}
    pairs = defaultdict(list)
    for leg in _legs(conn, currency, pairs_only=True):
        if leg.related or leg.reference:
            pairs[leg.flow, leg.related or leg.reference].append(leg)
    for debit, credit in _unique_pairs(pairs):
        active.pop((debit.id, credit.id), None)
    return {txn: edge for endpoints, edge in active.items() for txn in endpoints}


def settle(conn: Connection, currency: str) -> None:
    reserved = set()
    applied = defaultdict(int)
    for edge in conn.execute("""SELECT r.*,t.amount_cents FROM transaction_relationships r
            JOIN transactions t ON t.id=r.source_transaction_id WHERE r.relationship_kind<>'payment_for'"""):
        reserved.add(edge['source_transaction_id'])
        if edge['relationship_kind'] == 'transfer_pair':
            reserved.add(edge['target_transaction_id'])
        elif edge['status'] == 'active':
            applied[edge['target_transaction_id']] += edge['amount_cents']
    originals, offsets, pairs = defaultdict(list), defaultdict(list), defaultdict(list)
    for leg in _legs(conn, currency):
        if leg.flow in _PAIR and (leg.related or leg.reference):
            pairs[leg.flow, leg.related or leg.reference].append(leg)
        elif leg.flow in _OFFSETS and leg.related and leg.id not in reserved:
            offsets[leg.related].append(leg)
        elif leg.reference and leg.flow in {'purchase', 'fee'}:
            originals[leg.reference].append(leg)
    for debit, credit in _unique_pairs(pairs):
        if debit.id not in reserved and credit.id not in reserved:
            _link(conn, 'transfer_pair', debit, credit)
    for ref, credits in offsets.items():
        if len(originals[ref]) != 1:
            continue
        original = originals[ref][0]
        if sum(c.amount for c in credits) + applied[original.id] > -original.amount:
            continue
        for credit in credits:
            if credit.date < original.date:
                continue
            if credit.flow != 'reimbursement' and credit.account != original.account:
                continue
            _link(conn, _OFFSETS[credit.flow], credit, original)
