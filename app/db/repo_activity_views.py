"""Household Activity presets. Only validated filter data crosses this boundary."""
from __future__ import annotations

import hmac
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from uuid import uuid4

from ..accounting.contract import FlowKind

FILTERS = ('q', 'category_id', 'account_id', 'date_from', 'date_to', 'flow_kind',
           'report_bucket', 'category_resolution', 'semantic_review')


class Conflict(ValueError):
    pass


class ReferenceUnavailable(ValueError):
    pass


class StalePreview(Conflict):
    def __init__(self):
        super().__init__('The filters changed or the preview expired. Open a fresh preview before saving.')


REFERENCES = (('account_id', 'account'), ('category_id', 'category'))


def validated(conn, raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or raw.keys() - set(FILTERS):
        raise ValueError('This view contains an unsupported filter.')
    if not all(isinstance(value, str) for value in raw.values()):
        raise ValueError('This view contains an invalid filter value.')
    values = {key: value for key, value in raw.items() if value != ''}
    if 'q' in values:
        term = values['q'].strip()
        if not term or len(term) > 500 or not term.isprintable():
            raise ValueError('Use a search term of 1 to 500 printable characters.')
        values['q'] = term
    for key, label in REFERENCES:
        if key not in values:
            continue
        value = values[key]
        if not re.fullmatch(r'[1-9][0-9]{0,18}', value):
            raise ReferenceUnavailable(f'The selected {label} is not available.')
        if key == 'account_id':
            row = conn.execute('SELECT 1 FROM accounts WHERE id=?', (value,)).fetchone()
        else:
            row = conn.execute('SELECT 1 FROM categories WHERE id=?', (value,)).fetchone()
        if row is None:
            raise ReferenceUnavailable(f'The selected {label} is not available.')
    for key in ('date_from', 'date_to'):
        if key in values:
            try:
                if date.fromisoformat(values[key]).isoformat() != values[key]:
                    raise ValueError
            except ValueError:
                raise ValueError('Use a valid fixed date in YYYY-MM-DD format.') from None
    if 'date_from' in values and 'date_to' in values and values['date_from'] > values['date_to']:
        raise ValueError('From must be on or before To.')
    for key, allowed, label in [('flow_kind', set(FlowKind), 'accounting flow'),
                                ('semantic_review', {'1'}, 'review filter'),
                                ('report_bucket', {'income', 'expense'}, 'report scope'),
                                ('category_resolution', {'accepted'}, 'category scope')]:
        if key in values and values[key] not in allowed:
            raise ValueError(f'The selected {label} is not supported.')
    if 'category_resolution' in values and 'category_id' not in values:
        raise ValueError('Accepted contributions require a category.')
    return values


def list_views(conn):
    return conn.execute('SELECT id,name,revision FROM activity_views ORDER BY name,id').fetchall()


def _distinct_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Repeated filter key')
    return result


def open_view(conn, view_id):
    row = conn.execute('SELECT name,definition,account_ref,category_ref FROM activity_views WHERE id=?', (view_id,)).fetchone()
    if row is None:
        raise LookupError('This saved view no longer exists.')
    try:
        raw = json.loads(row['definition'], object_pairs_hook=_distinct_keys)
    except (ValueError, RecursionError):
        raise ValueError('This saved view has an unreadable definition.') from None
    filters = validated(conn, raw)
    if filters != raw:
        raise ValueError('This saved view has an invalid filter definition.')
    for key, ref, label in [('account_id', 'account_ref', 'account'), ('category_id', 'category_ref', 'category')]:
        if filters.get(key) != (str(row[ref]) if row[ref] is not None else None):
            raise ValueError(f'The selected {label} is no longer available.')
    return row['name'], filters


def _name(name):
    name = name.strip()
    if not name or len(name) > 80 or not name.isprintable():
        raise ValueError('Enter a view name of 1 to 80 printable characters.')
    return name


@dataclass(frozen=True)
class SavedPages:
    """A saved definition is immutable. Its live rows can change between pages."""
    view_id: str
    key: bytes = field(repr=False)

    def sign(self, position: str, projection: str) -> str:
        payload = json.dumps(['saved-page', self.view_id, projection, position]).encode()
        return position + '.' + hmac.digest(self.key, payload, 'sha256').hex()

    def position(self, cursor: str, projection: str) -> str | None:
        if len(cursor) > 128:
            return None
        position = cursor.partition('.')[0]
        if not hmac.compare_digest(cursor.encode(), self.sign(position, projection).encode()):
            return None
        return position


@dataclass(frozen=True)
class Preview:
    filters: dict[str, str]
    labels: dict[str, str]
    confirmation: str


def preview(conn, raw, key: bytes) -> Preview:
    filters = validated(conn, raw)
    labels = {}
    incarnations = {}
    for field, label in REFERENCES:
        if field not in filters:
            continue
        if field == 'account_id':
            row = conn.execute("""SELECT a.name,i.incarnation FROM accounts a
                                  JOIN activity_reference_incarnations i ON i.account_id=a.id
                                  WHERE a.id=?""", (filters[field],)).fetchone()
        else:
            row = conn.execute("""SELECT c.name,i.incarnation FROM categories c
                                  JOIN activity_reference_incarnations i ON i.category_id=c.id
                                  WHERE c.id=?""", (filters[field],)).fetchone()
        if row is None:
            raise ReferenceUnavailable(f'The selected {label} is not available.')
        labels[field], incarnations[field] = row
    # No pending drafts, signing keys or proof values are persisted. Bind the
    # exact displayed labels as well as the selected identities and filters.
    payload = json.dumps([filters, labels, incarnations], sort_keys=True).encode()
    return Preview(filters, labels, hmac.digest(key, payload, 'sha256').hex())


class NameConflict(Conflict):
    def __init__(self, shown: Preview):
        super().__init__('A view already has that name. Choose another name.')
        self.shown = shown


def verified_preview(conn, raw, confirmation: str, key: bytes) -> Preview:
    # Verify inside the same read snapshot or write transaction that consumes it.
    try:
        shown = preview(conn, raw, key)
    except ReferenceUnavailable:
        if confirmation:
            raise StalePreview() from None
        raise
    if not hmac.compare_digest(confirmation.encode(), shown.confirmation.encode()):
        raise StalePreview()
    return shown


def create(conn, name, raw, confirmation: str, key: bytes):
    shown = verified_preview(conn, raw, confirmation, key)
    definition = shown.filters
    view_id = uuid4().hex
    try:
        conn.execute('INSERT INTO activity_views(id,name,definition,account_ref,category_ref) VALUES (?,?,?,?,?)',
                     (view_id, _name(name), json.dumps(definition, sort_keys=True),
                      definition.get('account_id'), definition.get('category_id')))
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorname != 'SQLITE_CONSTRAINT_UNIQUE':
            raise
        raise NameConflict(shown) from None
    return view_id


def manage(conn, view_id, revision, *, new_name=None):
    if new_name is None:
        changed = conn.execute('DELETE FROM activity_views WHERE id=? AND revision=?', (view_id, revision))
    else:
        try:
            changed = conn.execute('UPDATE activity_views SET name=?,revision=revision+1 WHERE id=? AND revision=?',
                                   (_name(new_name), view_id, revision))
        except sqlite3.IntegrityError:
            raise Conflict('A view already has that name. Choose another name.') from None
    if not changed.rowcount:
        raise Conflict('This view changed or was deleted. Check the saved views before trying again.')
