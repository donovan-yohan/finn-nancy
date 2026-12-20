"""FastAPI application factory. Runs the portal and, in-process, the background worker."""
from __future__ import annotations

import asyncio
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ..api.account_groups import router as account_groups_api_router
from ..api.category_targets import router as category_targets_api_router
from ..api.close_routes import router as close_api_router
from ..api.middleware import ApiGuardMiddleware
from ..api.authority import RequestAuthorityMiddleware, configure_server_logging, unhandled_error_response
from ..api.routes import router as api_router
from ..api.enrichment import router as enrichment_router
from ..api.finance_routes import router as finance_router
from ..api.saved_views import router as saved_views_router
from ..api.budget_routes import router as budget_router
from ..api.goal_routes import router as goal_api_router
from ..api.insights import router as insights_api_router
from ..api.manage import router as manage_api_router
from ..api.queues import router as queues_api_router
from ..api.structured_imports import router as structured_imports_api_router
from ..api.reconciliation import router as reconciliation_api_router
from ..api.review_routes import router as review_api_router
from ..banking.auto_sync import run_auto_sync
from ..banking.completion import run_link_completion
from ..banking.rogers_mailbox import RogersMailbox, run_mailbox
from ..banking.service import BankingService
from ..banking.web import build_router as build_banking_router
from ..channels import inbox, telegram
from ..config import get_settings
from ..db import engine, repo_embeddings
from ..llm.warm import warm
from ..reconcile.intake import run_recovery
from ..workers.runner import run_worker
from .match_review import MatchReviewRequired, match_review_response
from .routes.account_groups import router as account_groups_router
from .routes.actions import router as actions_router
from .routes.activity_review import router as activity_review_router
from .routes.activity_views import router as activity_views_router
from .routes.backlog import router as backlog_router
from .routes.chat import router as chat_router
from .routes.close import router as close_router
from .routes.category_targets import router as category_targets_router
from .routes.dashboard import router as dashboard_router
from .routes.monthly import router as monthly_router
from .routes.documents import router as documents_router
from .routes.goals import router as goals_router
from .routes.ledger import router as ledger_router
from .routes.manage import ReadOnlyCardForm, read_only_card_response, router as manage_router
from .routes.pwa import router as pwa_router
from .routes.recon import router as recon_router
from .routes.review import router as review_router
from .routes.structured_imports import router as structured_imports_router
from .routes.import_runs import router as import_runs_router
from .routes.statement_source import router as statement_source_router
from .routes.statements import router as statements_router

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    stop = asyncio.Event()
    if settings.embeddings_enabled:
        with engine.write_tx(settings.db_path) as conn:
            repo_embeddings.enqueue_embed_transactions(conn)
    worker_task = asyncio.create_task(run_worker(stop))
    banking = getattr(app.state, 'banking_service', None)
    recovery = asyncio.create_task(run_recovery(stop, banking)) if banking is not None else None
    link_task = asyncio.create_task(run_link_completion(stop, banking)) if banking is not None else None
    sync_stopping = threading.Event()
    sync_task = (asyncio.create_task(run_auto_sync(stop, sync_stopping, banking))
                 if banking is not None and banking.auto_sync_enabled() else None)
    mailbox = app.state.rogers_mailbox
    mail_task = (asyncio.create_task(run_mailbox(stop, mailbox))
                 if settings.email_alerts_enabled else None)
    telegram_stop = asyncio.Event()
    telegram_task = None
    telegram_runtime = telegram.TelegramRuntimeState(
        configured=telegram.telegram_credentials_configured(settings)
    )
    app.state.telegram_runtime = telegram_runtime
    app.state.telegram_task = None
    inbox_watcher = None
    inbox_scan_task = None
    if telegram_runtime.configured:
        telegram_task = asyncio.create_task(
            telegram.run_poller(
                telegram_stop,
                runtime_state=telegram_runtime,
            )
        )
        app.state.telegram_stop = telegram_stop
        app.state.telegram_task = telegram_task
    if settings.inbox_dir:
        inbox_watcher = inbox.start_watcher(settings.inbox_dir)
        inbox_scan_task = asyncio.create_task(asyncio.to_thread(inbox.safe_scan_existing, settings.inbox_dir))
        app.state.inbox_watcher = inbox_watcher
    asyncio.create_task(warm())  # fire-and-forget; swallows errors if endpoint is down
    app.state.worker_stop = stop
    try:
        yield
    finally:
        sync_stopping.set()
        mailbox.stopping.set()
        if telegram_task is not None:
            telegram_stop.set()
            try:
                await asyncio.wait_for(telegram_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                telegram_task.cancel()
        if inbox_watcher is not None:
            await asyncio.to_thread(inbox_watcher.stop)
        if inbox_scan_task is not None:
            try:
                await asyncio.wait_for(inbox_scan_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                inbox_scan_task.cancel()
        stop.set()
        if recovery is not None:
            await recovery
        try:
            await asyncio.wait_for(worker_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            worker_task.cancel()
        if link_task is not None:
            try:
                await asyncio.wait_for(link_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                link_task.cancel()
        if sync_task is not None:
            try:
                await asyncio.wait_for(sync_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                sync_task.cancel()
        if mail_task is not None:
            try:
                await asyncio.wait_for(mail_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                mail_task.cancel()


def create_app() -> FastAPI:
    configure_server_logging()
    app = FastAPI(title="finn-nancy", docs_url=None, redoc_url=None, lifespan=lifespan)
    settings = get_settings()
    banking = BankingService(
        db_path=settings.db_path,
        private_dir=settings.plaid_private_dir,
        credentials_file=settings.plaid_credentials_file,
        origin=settings.plaid_origin,
        completion_uri=settings.plaid_completion_uri,
        enabled=lambda: get_settings().plaid_enabled,
        strict_local=lambda: get_settings().strict_local_mode,
        read_only=lambda: get_settings().read_only,
        auto_sync_enabled=lambda: get_settings().plaid_auto_sync_enabled,
        sync_interval_seconds=settings.plaid_sync_interval_seconds,
        home_currency=settings.home_currency,
    )
    # A server restart invalidates pending confirmations, not saved views.
    app.state.activity_preview_key = secrets.token_bytes(32)
    app.state.banking_service = banking
    app.state.rogers_mailbox = RogersMailbox()
    app.add_middleware(ApiGuardMiddleware)
    app.add_middleware(RequestAuthorityMiddleware)
    app.add_exception_handler(MatchReviewRequired, match_review_response)
    app.add_exception_handler(ReadOnlyCardForm, read_only_card_response)
    app.add_exception_handler(Exception, unhandled_error_response)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(account_groups_router)
    app.include_router(actions_router)
    app.include_router(activity_views_router)
    app.include_router(activity_review_router)
    app.include_router(backlog_router)
    app.include_router(api_router)
    app.include_router(account_groups_api_router)
    app.include_router(category_targets_api_router)
    app.include_router(close_api_router)
    app.include_router(finance_router)
    app.include_router(enrichment_router)
    app.include_router(saved_views_router)
    app.include_router(budget_router)
    app.include_router(goal_api_router)
    app.include_router(insights_api_router)
    app.include_router(manage_api_router)
    app.include_router(queues_api_router)
    app.include_router(structured_imports_api_router)
    app.include_router(reconciliation_api_router)
    app.include_router(review_api_router)
    app.include_router(build_banking_router(banking, app.state.rogers_mailbox))
    app.include_router(chat_router)
    app.include_router(close_router)
    app.include_router(category_targets_router)
    app.include_router(dashboard_router)
    app.include_router(monthly_router)
    app.include_router(documents_router)
    app.include_router(goals_router)
    app.include_router(import_runs_router)
    app.include_router(ledger_router)
    app.include_router(manage_router)
    app.include_router(pwa_router)
    app.include_router(recon_router)
    app.include_router(review_router)
    app.include_router(statement_source_router)
    app.include_router(statements_router)
    app.include_router(structured_imports_router)
    return app


# Module-level app for `uvicorn app.web.app:app`.
app = create_app()
