"""Lifespan-owned Plaid polling; only an existing sync window may commit."""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import schedules

logger = logging.getLogger('uvicorn.error.banking')
POLL_SECONDS = 60
RETRY_SECONDS = schedules.RETRY_SECONDS


@dataclass(frozen=True)
class SyncSchedule:
    """The lifespan's default interval is a configuration check, not an Item override."""

    interval_seconds: int
    may_continue: Callable[[], bool]
    selected: schedules.Plan | None = None


class AutoSync:
    def __init__(self, service, schedule: SyncSchedule):
        self.service = service
        self.schedule = schedule

    def poll(self):
        if not self.schedule.may_continue():
            return
        due = self.service.due_sync_connections(self.schedule.interval_seconds, with_plans=True)
        for plan in due:
            if not self.schedule.may_continue():
                break
            try:
                self.service.sync(plan.connection_id, schedule=replace(self.schedule, selected=plan))
            except Exception as exc:  # don't stall another Item on an unexpected local error
                if schedules.failure_outcome(exc) in {'failed', 'repair'}:
                    logger.warning('{"event":"bank_auto_sync_failed"}')


async def run_auto_sync(stop: asyncio.Event, stopping: threading.Event, service) -> None:
    poller = AutoSync(service, SyncSchedule(service.sync_interval_seconds, lambda: not stopping.is_set()))
    while not stop.is_set():
        try:
            await asyncio.to_thread(poller.poll)
        except Exception:  # DB selection failure; retry on the next paced pass
            logger.warning('{"event":"bank_auto_sync_poll_failed"}')
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except TimeoutError:
            pass
