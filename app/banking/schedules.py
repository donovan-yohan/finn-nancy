"""The same connection-local schedule drives the overview, polling and dispatch."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil
from typing import NamedTuple

from .client import BankingError
from .service import CONSENT_VERSION, _LATEST_WINDOW

RETRY_SECONDS = 15 * 60
_NOT_AN_ATTEMPT = frozenset({'auto_sync_not_due', 'auto_sync_ineligible', 'sync_in_progress',
                            'connection_not_active', 'read_only', 'egress_blocked',
                            'current_member_consent_required', 'sync_consent_changed',
                            'stale_connection', 'stale_sync_window'})


def failure_outcome(exc: Exception) -> str | None:
    if isinstance(exc, BankingError):
        code = str(exc)
        if code in _NOT_AN_ATTEMPT:
            return None
        if code == 'ITEM_LOGIN_REQUIRED':
            return 'repair'
        if code == 'PRODUCT_NOT_READY':
            return 'not_ready'
    return 'failed'


def _utc(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace('+00:00', 'Z')


class Attempt(NamedTuple):
    outcome: str | None
    attempted_at: int | None
    retry_at: int | None

    def next_retry(self, now: float) -> int:
        # Keep receipts distinct even if two manual failures settle in one UTC second.
        return max(ceil(now + RETRY_SECONDS), (self.retry_at or 0) + 1)


class LocalBackoff(NamedTuple):
    generation: int
    persisted: Attempt
    failure: Attempt
    until: float

    def applies(self, generation, persisted) -> bool:
        return self.generation == generation and self.persisted == persisted


@dataclass(frozen=True)
class Plan:
    """A due selection also pins its consent, preference and last unsettled attempt."""

    connection_id: int
    generation: int
    consent_id: int | None
    enabled: bool
    interval_seconds: int
    revision: int
    blocker: str | None
    due_at: int
    persisted: Attempt
    receipt: Attempt
    retry_monotonic: float | None

    @property
    def state(self) -> str:
        if self.blocker:
            return 'blocked'
        return 'scheduled' if self.enabled else 'off'

    def due(self, now: int, elapsed: float) -> bool:
        return (self.state == 'scheduled' and self.due_at <= now
                and (self.retry_monotonic is None or self.retry_monotonic <= elapsed))

    def require_due(self, service, schedule, expected: Plan | None = None) -> None:
        if (not schedule.may_continue() or not service.auto_sync_enabled()
                or schedule.interval_seconds != service.sync_interval_seconds
                or self.state != 'scheduled' or (expected is not None and self != expected)):
            raise BankingError('auto_sync_ineligible')
        if not self.due(int(service.sync_clock()), service.sync_monotonic()):
            raise BankingError('auto_sync_not_due')

    def require_manual(self, expected: Plan) -> None:
        # Operator opt-in and account inclusion govern automatic work only.
        if self.blocker == 'read_only':
            raise BankingError('read_only')
        if self.blocker in ('member', 'consent'):
            raise BankingError('current_member_consent_required')
        if self.blocker not in (None, 'server_off', 'mapping'):
            raise BankingError('egress_blocked')
        if self.generation != expected.generation or self.persisted != expected.persisted:
            raise BankingError('stale_sync_window')


def _blocker(service, row, server_enabled):
    if service.read_only():
        return 'read_only'
    if row['state'] == 'needs_repair':
        return 'repair'
    if row['state'] != 'active':
        return 'disconnected'
    if not service.enabled() or service.strict_local():
        return 'network'
    if (service.private_dir is None or service.credentials_file is None
            or not service.private_dir.is_absolute() or not service.credentials_file.is_absolute()):
        return 'configuration'
    if not row['is_active'] or row['name_required']:
        return 'member'
    if not row['granted'] or row['version'] != CONSENT_VERSION:
        return 'consent'
    if not server_enabled:
        return 'server_off'
    if not row['mapped']:
        return 'mapping'
    return None


def plans(service, conn, connection_id=None):
    """Read one snapshot, without opening the private store or probing Plaid."""
    server_enabled = service.auto_sync_enabled()
    predicate = '' if connection_id is None else 'WHERE c.id=?'
    params = () if connection_id is None else (connection_id,)
    for row in conn.execute(f'''SELECT c.id, c.state, c.generation, m.is_active, m.name_required,
               cs.id AS consent_id, cs.version, cs.granted,
               s.enabled, s.interval_seconds, s.revision,
               t.outcome, t.attempted_at, t.retry_at,
               CAST(strftime('%s', ({_LATEST_WINDOW})) AS INTEGER) AS staged_at,
               EXISTS (SELECT 1 FROM bank_accounts ba
                   JOIN v_bank_bindings b ON b.bank_account_id=ba.id AND b.included=1
                   JOIN accounts a ON a.id=b.account_id AND a.is_active=1
                   WHERE ba.connection_id=c.id) AS mapped
        FROM bank_connections c JOIN household_members m ON m.id=c.member_id
        LEFT JOIN bank_consents cs ON cs.id=(SELECT MAX(id) FROM bank_consents WHERE member_id=c.member_id)
        LEFT JOIN bank_sync_schedules s ON s.connection_id=c.id
        LEFT JOIN bank_sync_attempts t ON t.connection_id=c.id
            AND (t.outcome!='repair' OR c.state='needs_repair')
        {predicate} ORDER BY c.id''', params):
        interval = row['interval_seconds'] or service.sync_interval_seconds
        enabled = server_enabled if row['revision'] is None else bool(row['enabled'])
        cadence = row['staged_at'] + interval if row['staged_at'] is not None else 0
        persisted = Attempt('repair' if row['state'] == 'needs_repair' else row['outcome'],
                            row['attempted_at'], row['retry_at'])
        # A local timer must never mask a newer committed result.
        with service._sync_lock:
            local = service._sync_backoff.get(row['id'])
        if local and not local.applies(row['generation'], persisted):
            local = None
        receipt = local.failure if local else persisted
        yield Plan(connection_id=row['id'], generation=row['generation'], consent_id=row['consent_id'],
                   enabled=enabled, interval_seconds=interval, revision=row['revision'] or 0,
                   blocker=_blocker(service, row, server_enabled), due_at=max(cadence, receipt.retry_at or 0),
                   persisted=persisted, receipt=receipt, retry_monotonic=local.until if local else None)


def current(service, conn, connection_id) -> Plan:
    plan = next(plans(service, conn, connection_id), None)
    if plan is None:
        raise BankingError('stale_connection')
    return plan


def record(conn, plan: Plan, outcome: str, now: float) -> Attempt:
    """Publish only after rechecking this attempt inside the writer transaction."""
    if outcome == 'repair':
        changed = conn.execute('''UPDATE bank_connections SET state='needs_repair',generation=generation+1
            WHERE id=? AND state='active' AND generation=?''', (plan.connection_id, plan.generation))
        if changed.rowcount != 1:
            raise BankingError('stale_sync_window')
        retry_at = None
    else:
        retry_at = plan.receipt.next_retry(now)
    conn.execute('''INSERT INTO bank_sync_attempts(connection_id,outcome,attempted_at,retry_at)
        VALUES (?,?,?,?) ON CONFLICT(connection_id) DO UPDATE SET outcome=excluded.outcome,
        attempted_at=excluded.attempted_at,retry_at=excluded.retry_at''',
        (plan.connection_id, outcome, int(now), retry_at))
    return Attempt(outcome, int(now), retry_at)


def describe(service, conn, connection):
    plan = current(service, conn, connection['id'])
    next_attempt = None
    if plan.state == 'scheduled':
        now = service.sync_clock()
        next_attempt = max(int(now), plan.due_at)
        if plan.retry_monotonic is not None:
            remaining = plan.retry_monotonic - service.sync_monotonic()
            if remaining > 0:
                next_attempt = max(next_attempt, ceil(now + remaining))
    return {
        'enabled': plan.enabled, 'inherited': plan.revision == 0,
        'interval_seconds': plan.interval_seconds, 'revision': plan.revision,
        'state': plan.state, 'blocker': plan.blocker, 'next_attempt_at': _utc(next_attempt),
        'outcome': plan.receipt.outcome, 'attempted_at': _utc(plan.receipt.attempted_at),
        'retry_at': _utc(plan.receipt.retry_at), 'attempt_unsaved': plan.receipt != plan.persisted,
    }
