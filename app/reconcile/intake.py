"""Post-commit bank intake and statement reconciliation inside the approval writer."""
from __future__ import annotations

import asyncio
import logging
from sqlite3 import Connection, Row

from ..config import get_settings
from ..db import engine, repo_documents, repo_period_policy, repo_statement_expectations
from . import intake_sources as sources
from . import intake_links, posting

log = logging.getLogger(__name__)


def _record(conn: Connection, row: Row, state: str, reason: str, target: str | None = None,
            reference: str = '') -> None:
    key = row['incarnation'], row['revision']
    last = conn.execute("""SELECT state,reason,transaction_incarnation FROM intake_events
        WHERE incarnation=? AND revision=? ORDER BY id DESC LIMIT 1""", key).fetchone()
    if not last or tuple(last) != (state, reason, target):
        conn.execute("""INSERT INTO intake_events
            (source,incarnation,revision,state,reason,transaction_incarnation,reference_hash) VALUES (?,?,?,?,?,?,?)""",
            (row['source'], *key, state, reason, target, reference))


def _apply(conn: Connection, row: Row, currency: str, banking, peers) -> str:
    # One bad row must not roll back a valid neighbor, nor leave half a booking.
    conn.execute('SAVEPOINT intake_effect')
    try:
        event = sources.validate(conn, row, currency, banking)
        target, created, reason = posting.reconcile(conn, event, peers)
        _record(conn, row, 'posted' if created else 'linked', reason, target, event.reference)
    except sources.Hold as exc:
        state, reason = 'held', str(exc)
    except repo_period_policy.PeriodPolicyError:
        state, reason = 'held', 'closed_period'
    except Exception as exc:
        log.warning('Local posting deferred (%s)', type(exc).__name__)
        state, reason = 'retry', 'posting_interrupted'
    else:
        conn.execute('RELEASE intake_effect')
        return 'committed'
    conn.execute('ROLLBACK TO intake_effect')
    conn.execute('RELEASE intake_effect')
    _record(conn, row, state, reason)
    return state


def _process(conn: Connection, currency: str, banking=None) -> bool:
    rows = sources.statements(conn)
    if banking is not None and banking.enabled() and not banking.strict_local():
        rows += sources.bank_rows(conn, None)
    peers = posting.cohort(rows)
    documents = set()
    interrupted = False
    # Establish primary effects before corroborating secondary observations.
    for row in sorted(rows, key=lambda r: r['role'] != 'primary'):
        result = _apply(conn, row, currency, banking, peers)
        if result == 'retry':
            interrupted = True
        elif result == 'committed':
            if row['source'] == 'statement':
                documents.add(row['origin'])
    intake_links.settle(conn, currency)
    for document in sorted(documents):
        result, _ = repo_statement_expectations.sync_document_reconciliation(
            conn, document, actor='system:intake', reason='Reconciled current posted statement evidence')
        if result and result['lifecycle_state'] == 'reconciled':
            repo_documents.set_status(conn, document, 'matched')
    return not interrupted


def after_statement(conn: Connection, document_id: int) -> None:
    settings = get_settings()
    if settings.read_only:
        return
    sources.admit_statement(conn, document_id)
    _process(conn, settings.home_currency)


def _ready(conn: Connection, service) -> bool:
    # Skip the reserved writer on an idle installation. This is only a hint;
    # decisions always reload the current revisions inside BEGIN IMMEDIATE.
    if sources.statements(conn) or intake_links.has_unsettled(conn):
        return True
    return service.enabled() and not service.strict_local() and bool(sources.bank_rows(conn, None))


def recover(service) -> bool:
    """Retry only unconsumed evidence. No provider access or report-side writes."""
    try:
        if service.read_only():
            return True
        with engine.read_conn(service.db_path) as conn:
            if not _ready(conn, service):
                return True
        with engine.write_tx(service.db_path) as conn:
            if not service.read_only():
                return _process(conn, service.home_currency, service)
    except Exception as exc:
        # An admitted source without an outcome is itself the durable retry key.
        log.warning('Intake recovery deferred (%s)', type(exc).__name__)
        return False
    return True


async def run_recovery(stop: asyncio.Event, service) -> None:
    """Wake on restart and revisit interruptions independently of model availability."""
    delay = 30
    while not stop.is_set():
        settled = await asyncio.to_thread(recover, service)
        try:
            await asyncio.wait_for(stop.wait(), timeout=300 if settled else delay)
        except TimeoutError:
            delay = 30 if settled else min(300, delay * 2)


def after_bank(service, connection_id: int) -> None:
    # Other connections may now have corroboration. Check each one's own consent.
    if connection_id and not service.read_only() and service.enabled() and not service.strict_local():
        recover(service)
