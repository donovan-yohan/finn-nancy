"""Local control of one connector's schedule. No provider or accounting writes."""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3

from ..db import engine, migrate
from .client import BankingError


_INTERVALS = (900, 1800, 3600, 7200, 14400, 21600, 43200, 86400)


def _label(seconds: int) -> str:
    if seconds % 3600 == 0:
        return '1 hour' if seconds == 3600 else f'{seconds // 3600} hours'
    return f'{seconds // 60} minutes' if seconds % 60 == 0 else f'{seconds} seconds'


def _pairing_id(client_digest: str, member_id: int, connection_id: int) -> str:
    # A public comparison value, never accepted from HTTP as a credential.
    return hashlib.sha256(f'bank-sync:{member_id}:{connection_id}:{client_digest}'.encode()).hexdigest()


def _pairing_code(conn, target, fingerprint: str) -> str | None:
    # This is a transcription check, not identity proof. A wrong copy must not
    # evict the current editor from a different connection or household.
    household = migrate.read_database_identity(conn)
    if not household:
        return None
    scope = f"{household}:{target['member_id']}:{target['id']}:{target['access_revision']}"
    check = hashlib.sha256(f'{scope}:{fingerprint}'.encode()).hexdigest()[:12]
    return f'{fingerprint}-{check}'


def bind_new_connection(conn, session, connection_id: int, interval_seconds: int) -> None:
    """Only the transaction that consumed a new Item may grant Link authority."""
    conn.execute('''INSERT INTO bank_sync_schedules(connection_id, enabled, interval_seconds, revision)
                    VALUES (?, 0, ?, 1)''', (connection_id, interval_seconds))
    client = conn.execute('SELECT client_digest FROM bank_link_schedule_clients WHERE session_id=?',
                          (session['id'],)).fetchone()
    if client is not None:  # Pre-upgrade pending links do not contain client proof.
        pairing_id = _pairing_id(client['client_digest'], session['member_id'], connection_id)
        conn.execute('''INSERT INTO bank_sync_grants(connection_id, revision, member_id, pairing_id, source)
                        VALUES (?, 1, ?, ?, 'link')''', (connection_id, session['member_id'], pairing_id))


def _target(conn: sqlite3.Connection, connection_id: int):
    return conn.execute('''SELECT c.id, c.member_id, c.state, m.is_active, m.name_required,
               g.member_id AS grantee, g.pairing_id, COALESCE(g.revision,0) AS access_revision,
               cs.id AS consent_id, cs.granted, cs.version, COALESCE(s.revision,0) AS revision
        FROM bank_connections c JOIN household_members m ON m.id=c.member_id
        LEFT JOIN bank_sync_schedules s ON s.connection_id=c.id
        LEFT JOIN bank_sync_grants g ON g.connection_id=c.id AND g.revision=(
            SELECT MAX(revision) FROM bank_sync_grants WHERE connection_id=c.id)
        LEFT JOIN bank_consents cs ON cs.id=(SELECT MAX(id) FROM bank_consents WHERE member_id=c.member_id)
        WHERE c.id=?''', (connection_id,)).fetchone()


def _active(target) -> bool:
    return bool(target['is_active'] and not target['name_required'] and target['state'] in ('active', 'needs_repair'))


def permission(target, client_digest, *, read_only, consent_version):
    fingerprint = (_pairing_id(client_digest, target['member_id'], target['id']) if client_digest else None)
    authorized = bool(fingerprint and target['grantee'] == target['member_id'] and
                      secrets.compare_digest(fingerprint, target['pairing_id']))
    can_edit = authorized and _active(target) and not read_only
    return {
        'authorized': authorized,
        'can_edit': can_edit,
        'can_enable': bool(can_edit and target['granted'] and target['version'] == consent_version),
        'access_revision': target['access_revision'],
        'consent_id': target['consent_id'],
        'pairing_id': fingerprint if not authorized and _active(target) and not read_only else None,
    }


def controls(conn, connection_id, client_digest, *, read_only, consent_version, interval_seconds, default_seconds):
    target = _target(conn, connection_id)
    access = permission(target, client_digest, read_only=read_only, consent_version=consent_version)
    if access['pairing_id']:
        access['pairing_id'] = _pairing_code(conn, target, access['pairing_id'])
    choices = sorted({*_INTERVALS, interval_seconds, default_seconds})
    return {**access, 'intervals': [{'seconds': value, 'label': _label(value)} for value in choices]}


def save(service, client_digest, *, connection_id: int, member_id: int, enabled: bool,
         interval_seconds: int, expected_revision: int, expected_access_revision: int,
         expected_consent_id: int | None, consent_version: str):
    if type(interval_seconds) is not int or not 900 <= interval_seconds <= 86400 or type(enabled) is not bool:
        raise BankingError('invalid_interval')
    with engine.write_tx(service.db_path) as conn:
        service.writable()
        target = _target(conn, connection_id)
        if not target or target['member_id'] != member_id:
            raise BankingError('schedule_access_required')
        access = permission(target, client_digest, read_only=False, consent_version=consent_version)
        if not access['authorized']:
            raise BankingError('schedule_access_required')
        if not access['can_edit']:
            raise BankingError('connection_not_active')
        if target['revision'] != expected_revision or access['access_revision'] != expected_access_revision:
            raise BankingError('stale_schedule')
        if access['consent_id'] != expected_consent_id:
            raise BankingError('stale_consent')
        if enabled and not access['can_enable']:
            raise BankingError('current_member_consent_required')
        conn.execute('''INSERT INTO bank_sync_schedules(connection_id, enabled, interval_seconds, revision)
                        VALUES (?, ?, ?, 1) ON CONFLICT(connection_id) DO UPDATE SET
                        enabled=excluded.enabled, interval_seconds=excluded.interval_seconds,
                        revision=revision+1''', (connection_id, int(enabled), interval_seconds))
        return {'status': 'saved', 'revision': expected_revision + 1}


def pair(db_path, *, member_id, connection_id, pairing_id, expected_access_revision, read_only):
    """Privileged local recovery only. Verify the connector out of band first."""
    if read_only or not re.fullmatch('[a-f0-9]{64}-[a-f0-9]{12}', pairing_id):
        raise BankingError('schedule_pairing_refused')
    fingerprint = pairing_id.partition('-')[0]
    with engine.write_tx(db_path) as conn:
        target = _target(conn, connection_id)
        if (not target or target['member_id'] != member_id or not _active(target)
                or target['access_revision'] != expected_access_revision
                or _pairing_code(conn, target, fingerprint) != pairing_id):
            raise BankingError('schedule_pairing_refused')
        conn.execute('''INSERT INTO bank_sync_grants(connection_id, revision, member_id, pairing_id, source)
                        VALUES (?, ?, ?, ?, 'operator')''',
                     (connection_id, expected_access_revision + 1, member_id, fingerprint))
