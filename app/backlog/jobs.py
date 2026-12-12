"""Backlog receipts and worker checkpoints share one durable job row."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from typing import NamedTuple
from uuid import uuid4

from ..config import get_settings
from ..db import engine, repo_jobs

MAX_LIMIT = 100_000
DEFAULT_LIMIT = 25


class ReadOnly(ValueError):
    pass


class JobConflict(ValueError):
    pass


class Candidate(NamedTuple):
    transaction_id: int
    split_id: int
    incarnation: str
    revision: int
    category_id: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Candidate:
        return cls(row['id'], row['transaction_split_id'], row['incarnation'], row['revision'], row['category_id'])


@dataclass(frozen=True)
class SuggestionJob:
    job_id: int
    batch: str
    limit: int
    include_closed: bool
    status: str
    attempts: int
    candidates: tuple[Candidate, ...] | None = None

    def require_current_attempt(self, conn: sqlite3.Connection) -> None:
        if not conn.execute(
            "SELECT 1 FROM jobs WHERE type='backlog_suggest' AND id=? AND status='running' AND attempts=?",
            (self.job_id, self.attempts),
        ).fetchone():
            raise JobConflict('Backlog claim is no longer current.')


def by_id(conn: sqlite3.Connection, job_id: int) -> SuggestionJob | None:
    row = conn.execute(
        "SELECT id, payload_json, status, attempts FROM jobs WHERE type='backlog_suggest' AND id=?",
        (job_id,),
    ).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row['payload_json'])
    except (ValueError, RecursionError):
        raise JobConflict('Invalid backlog job.') from None
    if not isinstance(payload, dict):
        raise JobConflict('Invalid backlog job.')
    limit = payload.get('limit', DEFAULT_LIMIT)
    closed = payload.get('include_closed', False)
    batch = payload.get('batch', '')
    if (type(limit) is not int or not 1 <= limit <= MAX_LIMIT
            or not isinstance(closed, bool) or not isinstance(batch, str)):
        raise JobConflict('Invalid backlog job.')
    candidates = payload.get('candidates')
    if candidates is not None:
        if not isinstance(candidates, list) or len(candidates) > limit:
            raise JobConflict('Invalid backlog selection.')
        try:
            candidates = tuple(Candidate(*item) for item in candidates)
        except TypeError:
            raise JobConflict('Invalid backlog selection.') from None
    return SuggestionJob(job_id, batch, limit, closed, row['status'], row['attempts'], candidates)


def running(conn: sqlite3.Connection, claim: sqlite3.Row) -> SuggestionJob:
    job = by_id(conn, claim['id'])
    # claim_next returns the row from before its attempt increment.
    if not job or job.status != 'running' or job.attempts != claim['attempts'] + 1:
        raise JobConflict('Backlog claim is no longer current.')
    if job.candidates is None and job.attempts > 1 and 'candidates' not in json.loads(claim['payload_json']):
        # A pre-checkpoint worker may have committed proposals under a shared legacy label.
        raise JobConflict('Cannot recover an untracked backlog selection.')
    return job


def checkpoint(conn: sqlite3.Connection, job: SuggestionJob, candidates: tuple[Candidate, ...]) -> None:
    # NULL means not selected; [] is final, even if the worker dies before mark_done.
    updated = conn.execute(
        """UPDATE jobs SET payload_json=json_set(payload_json, '$.candidates', json(?))
           WHERE id=? AND type='backlog_suggest' AND status='running' AND attempts=?
             AND (json_extract(payload_json, '$.candidates') IS NULL OR ?)""",
        (json.dumps(candidates), job.job_id, job.attempts, not candidates),
    )
    if not updated.rowcount:
        raise JobConflict('Backlog selection changed.')


def by_request(conn: sqlite3.Connection, operation_key: str) -> SuggestionJob | None:
    matches = conn.execute(
        """SELECT id FROM jobs WHERE type='backlog_suggest'
           AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.operation_key') END = ?
           LIMIT 2""", (operation_key,),
    ).fetchall()
    if len(matches) > 1:
        raise JobConflict('Ambiguous backlog request.')
    return by_id(conn, matches[0]['id']) if matches else None


def enqueue(*, limit: int, include_closed: bool, operation_key: str | None = None) -> SuggestionJob:
    settings = get_settings()
    if settings.read_only:
        raise ReadOnly('backlog suggestions are disabled in read-only mode')
    with engine.write_tx(settings.db_path) as conn:
        # BEGIN IMMEDIATE serializes key lookup and admission across processes.
        if operation_key is not None and (prior := by_request(conn, operation_key)):
            if prior.limit != limit or prior.include_closed != include_closed:
                raise JobConflict('Backlog request already used for different options.')
            return prior
        batch = uuid4().hex
        payload = {'batch': batch, 'limit': limit, 'include_closed': include_closed, 'candidates': None}
        if operation_key is not None:
            payload['operation_key'] = operation_key
        job_id = repo_jobs.enqueue(conn, 'backlog_suggest', payload)
    return SuggestionJob(job_id, batch, limit, include_closed, 'pending', 0)


def proposal_ids(conn: sqlite3.Connection, job: SuggestionJob, *, limit: int, offset: int) -> list[int] | None:
    # Old batches used wall-clock seconds. Two jobs can share one label.
    if not re.fullmatch(r'[0-9a-f]{32}', job.batch):
        return None
    rows = conn.execute(
        """SELECT id FROM proposed_actions WHERE kind='recategorization' AND agent_run_id=?
           ORDER BY id LIMIT ? OFFSET ?""", (f'backlog:{job.batch}', limit, offset),
    )
    return [row['id'] for row in rows]
