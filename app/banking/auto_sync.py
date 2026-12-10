"""Lifespan-owned Plaid polling; only an existing sync window may commit."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .client import BankingError

logger = logging.getLogger('uvicorn.error.banking')
POLL_SECONDS = 60
RETRY_SECONDS = 15 * 60
_NOT_AN_ATTEMPT = frozenset({'auto_sync_not_due', 'auto_sync_ineligible', 'sync_in_progress',
                            'connection_not_active', 'read_only', 'egress_blocked',
                            'current_member_consent_required', 'sync_consent_changed',
                            'stale_connection', 'stale_sync_window'})


@dataclass(frozen=True)
class SyncSchedule:
    interval_seconds: int
    may_continue: Callable[[], bool]


class AutoSync:
    def __init__(self, service, schedule: SyncSchedule, *, clock=time.monotonic):
        self.service = service
        self.schedule = schedule
        self.clock = clock
        self.retry_at: dict[int, float] = {}

    def poll(self):
        if not self.schedule.may_continue():
            return
        due = self.service.due_sync_connections(self.schedule.interval_seconds)
        self.retry_at = {cid: self.retry_at[cid] for cid in due if cid in self.retry_at}
        for cid in due:
            if not self.schedule.may_continue():
                break
            if self.clock() < self.retry_at.get(cid, 0):
                continue
            try:
                result = self.service.sync(cid, schedule=self.schedule)
            except BankingError as exc:
                if str(exc) in _NOT_AN_ATTEMPT:
                    continue
                self.retry_at[cid] = self.clock() + RETRY_SECONDS
                logger.warning('{"event":"bank_auto_sync_failed"}')
            except Exception as exc:  # don't stall another Item on an unexpected local error
                self.retry_at[cid] = self.clock() + RETRY_SECONDS
                logger.warning('{"event":"bank_auto_sync_failed","error":"%s"}', type(exc).__name__)
            else:
                if result['status'] == 'not_ready':
                    self.retry_at[cid] = self.clock() + RETRY_SECONDS
                else:
                    self.retry_at.pop(cid, None)


async def run_auto_sync(stop: asyncio.Event, stopping: threading.Event, service, *,
                        enabled: Callable[[], bool], interval_seconds: int) -> None:
    poller = AutoSync(service, SyncSchedule(interval_seconds, lambda: not stopping.is_set() and enabled()))
    while not stop.is_set():
        try:
            await asyncio.to_thread(poller.poll)
        except Exception as exc:  # DB selection failure; retry on the next paced pass
            logger.warning('{"event":"bank_auto_sync_poll_failed","error":"%s"}', type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except TimeoutError:
            pass
