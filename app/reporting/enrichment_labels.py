"""A label refers to the original operation that justified that field, even after undo."""
from dataclasses import dataclass
from sqlite3 import Connection

from ..actions.category_state import state_digest
from ..db import migrate
from .enrichment_evidence import FIELDS, Support


Catalogue = dict[int, dict]
Sources = dict[str, str]


def expense_categories(conn: Connection) -> Catalogue:
    return {r['id']: dict(r) for r in conn.execute('''SELECT c.id,c.name,i.incarnation
        FROM categories c JOIN activity_reference_incarnations i ON i.category_id=c.id
        WHERE c.kind='expense' AND c.id>0 AND trim(c.name)<>''
          AND lower(trim(c.name)) NOT IN ('uncategorized','other purchases') ORDER BY c.name,c.id''')}


@dataclass(frozen=True)
class Target:
    transaction_id: int
    split_id: int
    incarnation: str
    identity: str
    revision: int
    legacy: bool

    def matches(self, event: dict) -> bool:
        if (event['transaction_id'], event['split_id']) != (self.transaction_id, self.split_id):
            return False
        # Receipts from migration 055 predate split identities. Only the split
        # present at upgrade can carry such a receipt, never a reused row ID.
        if 'target' not in event['evidence']:
            return self.legacy and event['action'] in ('set', 'undo')
        return event['evidence']['target'] == self.identity


def target(conn: Connection, txn: int, split_id: int) -> Target | None:
    row = conn.execute('''SELECT i.incarnation,i.revision,s.incarnation split,a.incarnation account
        FROM activity_subject_incarnations i JOIN transactions t ON t.id=i.transaction_id
        JOIN activity_reference_incarnations a ON a.account_id=t.account_id
        JOIN transaction_splits p ON p.transaction_id=t.id LEFT JOIN metadata_split_identities s ON s.split_id=p.id
        WHERE t.id=? AND p.id=?''', (txn, split_id)).fetchone()
    if not row:
        return None
    identity = state_digest(dict(household=migrate.read_database_identity(conn), account=row['account'],
                                 transaction=row['incarnation'], split_id=split_id, split=row['split']))
    return Target(txn, split_id, row['incarnation'], identity, row['revision'], row['split'] is None)


def sources(event: dict | None) -> Sources:
    if not event:
        return {}
    if 'label_sources' in event:
        return event['label_sources']
    if event['action'] == 'set':
        return {key: event['operation_key'] for key in FIELDS.values() if key in event}
    return {}


@dataclass(frozen=True)
class Labels:
    posting: Target | None
    support: Support
    categories: Catalogue
    events: dict[str, dict]

    def binding(self, key: str, value: str | int) -> str:
        assert self.posting is not None
        category = self.categories.get(value) if key == 'category_id' and isinstance(value, int) else None
        return state_digest(dict(revision=self.posting.revision, decision=self.support.decisions.get(key),
                                 category=category))

    def _valid(self, key: str, event: dict) -> bool:
        value = event[key]
        if not self.posting or not self.posting.matches(event) or not self.support.accepts(key, value):
            return False
        if key == 'category_id' and value not in self.categories:
            return False
        evidence = event['evidence']
        if 'target' in evidence and evidence['bindings'].get(key) != self.binding(key, value):
            return False
        if event['action'] == 'annotate':
            return key in event['provenance']
        # A different example with the same value does not inherit this claim.
        return self.support.offer.get(key) == value and any(
            FIELDS[c['claim_kind']] == key and c in self.support.examples for c in evidence['claims'])

    def live(self, snapshot: Sources) -> Sources:
        return {key: op for key, op in snapshot.items() if op in self.events and self._valid(key, self.events[op])}

    def values(self, snapshot: Sources) -> dict:
        result = {key: self.events[op][key] for key, op in snapshot.items()}
        if 'category_id' in result:
            result['category'] = self.categories[result['category_id']]['name']
        return result

    def project(self, entry: dict, head: dict | None) -> Sources:
        active = self.live(sources(head))
        values = self.values(active)
        entry['metadata_event_id'] = max((self.events[op]['id'] for op in active.values()), default=None)
        entry['display_merchant'] = values.get('merchant')
        for split in entry['splits']:
            split.update(display_category=values.get('category'), display_category_id=values.get('category_id'))
        return active
