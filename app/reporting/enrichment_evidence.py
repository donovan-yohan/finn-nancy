"""Resolve a display offer from confirmed examples, not provider suggestions."""
from dataclasses import dataclass, field
from sqlite3 import Connection

from ..db import repo_merchant_knowledge as knowledge
from ..reconcile.descriptor_normalization import DescriptorNormalizationError, normalize_descriptor_v2
from ..reconcile.merchant_resolution import _resolve_claim_kind
from ..reconcile.posting_rules import classify


@dataclass
class Support:
    blocked_by: str | None = None
    offer: dict = field(default_factory=dict)
    examples: list[dict] = field(default_factory=list)


def _descriptors(conn: Connection, entry: dict) -> set[str]:
    # Use the same whole-marker parser that posted the purchase. Never strip
    # store numbers or infer a merchant from equal amounts or nearby rows.
    proofs = conn.execute('''SELECT p.source,p.description,p.source_code,o.merchant,p.is_current,p.amount_cents,
        (SELECT wrong FROM activity_review_events WHERE incarnation=p.incarnation ORDER BY id DESC LIMIT 1) disputed,
        (SELECT wrong FROM activity_review_events WHERE incarnation=i.incarnation ORDER BY id DESC LIMIT 1) wrong
        FROM v_posting_sources p JOIN activity_subject_incarnations i ON i.transaction_id=p.transaction_id
        LEFT JOIN bank_observations o ON p.source='bank' AND o.id=p.revision
        WHERE p.transaction_id=?''', (entry['id'],))
    names, originals = set(), set()
    for p in proofs:
        meaning = classify(p['description'], entry['amount_cents'], code=p['source_code'] or '')
        if (not p['is_current'] or p['disputed'] or p['wrong'] or p['amount_cents'] != entry['amount_cents']
                or meaning.flow != 'purchase' or not meaning.merchant):
            return set()
        names.add(normalize_descriptor_v2(meaning.merchant).value)
        if p['merchant']:
            names.add(normalize_descriptor_v2(p['merchant']).value)
        if p['source'] == ('bank' if entry['source'] == 'bank_feed' else 'statement'):
            originals.add((p['description'], p['merchant'] or ''))
    if len(names) != 1 or (entry['description'], entry['counterparty']) not in originals:
        return set()
    return names | {normalize_descriptor_v2(description).value for description, _ in originals}


def _example(conn: Connection, claim: dict) -> dict | None:
    # A decision about one part of a different basket cannot classify this one.
    txn, split = claim['transaction_id'], claim['transaction_split_id']
    row = conn.execute('''SELECT t.id,t.account_id,t.flow_kind,t.description,t.counterparty,t.source,t.amount_cents,
        s.category_id,s.amount_cents split_amount,c.kind,
        (SELECT count(*) FROM transaction_splits WHERE transaction_id=t.id) parts
        FROM transactions t LEFT JOIN transaction_splits s ON s.transaction_id=t.id AND s.id=?
        LEFT JOIN categories c ON c.id=s.category_id WHERE t.id=?''', (split, txn)).fetchone()
    if not row or row['account_id'] != claim['account_id'] or row['flow_kind'] != 'purchase':
        return None
    try:
        if row['source'] in ('bank_feed', 'statement'):
            names = _descriptors(conn, dict(row))
        else:
            names = {row['counterparty'] or row['description']}
        if not any(normalize_descriptor_v2(name).fingerprint == claim['pattern_fingerprint'] for name in names):
            return None
    except DescriptorNormalizationError:
        return None
    if claim['claim_kind'] == 'expense_category' and (
        row['parts'] != 1 or row['split_amount'] != row['amount_cents']
        or row['kind'] != 'expense' or row['category_id'] != claim['category_id']
        or claim['category_name'] in ('Uncategorized', 'Other purchases')
    ):
        return None
    return {key: claim[key] for key in ('claim_id', 'current_event_id', 'claim_kind', 'transaction_id',
                                        'transaction_split_id', 'canonical_name', 'category_id', 'category_name')}


def support(conn: Connection, entry: dict) -> Support:
    if entry['invalid'] or entry['source_changed'] or entry['semantic_status'] != 'complete':
        return Support('unverified_posting')
    if entry['meaning'] != 'purchase' or entry['source'] not in ('bank_feed', 'statement'):
        return Support('unsupported_posting')
    if len(entry['splits']) != 1:
        return Support('mixed_splits')
    txn = entry['id']
    try:
        descriptors = _descriptors(conn, entry)
    except DescriptorNormalizationError:
        descriptors = set()
    if not descriptors:
        return Support('uncertain_merchant')
    protected = {r[0] for r in conn.execute('''SELECT claim_kind FROM v_current_merchant_resolution_claims
        WHERE event_kind IN ('accepted','corrected','rejected') AND (transaction_id=? OR statement_line_id IN
        (SELECT id FROM statement_lines WHERE matched_transaction_id=?))
        UNION SELECT 'expense_category' FROM classification_labels WHERE transaction_id=?''', (txn, txn, txn))}
    if entry['splits'][0]['category'] != 'Uncategorized':
        protected.add('expense_category')
    if {'canonical_merchant', 'expense_category'} <= protected:
        return Support('confirmed')
    scope = knowledge.scope_for_transaction(conn, txn)
    result = Support()
    kinds: tuple[tuple[knowledge.ClaimKind, str], ...] = (('canonical_merchant', 'merchant'),
                                                          ('expense_category', 'category_id'))
    for kind, key in kinds:
        if kind == 'expense_category' and kind in protected:
            continue
        claims = [claim for descriptor in sorted(descriptors) for claim in knowledge.current_claims_for_descriptor(
            conn, descriptor=descriptor, scope=scope, claim_kind=kind)]
        if not claims:
            continue
        resolution = _resolve_claim_kind(claims, claim_kind=kind)
        # A confirmed merchant is not writable, but a conflicting identity
        # still disqualifies a category inferred from another purchase.
        targets = {(c['merchant_entity_id'], c['category_id']) for c in claims}
        if resolution.status != 'resolved' or len(targets) != 1 or any(c['event_kind'] == 'rejected' for c in claims):
            return Support('conflicting_evidence')
        if kind in protected:
            continue
        selected = [c for c in claims if c['claim_id'] in resolution.claim_ids and c['account_id'] == scope.account_id]
        if not selected:
            continue
        for claim in selected:
            example = _example(conn, claim)
            if not example:
                return Support('insufficient_evidence')
            result.examples.append(example)
        result.offer[key] = resolution.target_name if key == 'merchant' else resolution.target_id
    if not result.offer:
        return Support('confirmed' if protected else 'insufficient_evidence')
    return result
