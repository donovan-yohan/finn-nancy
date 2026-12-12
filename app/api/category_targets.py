"""Keyed access to the one-month experiment offered by Insights."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ..config import get_settings
from ..db import engine, repo_budgets, repo_category_targets as targets, repo_period_policy as periods
from .auth import require_api_token
from .private_json import PrivateJSONRoute


def _calendar_month(value: str) -> str:
    date.fromisoformat(value + '-01')
    return value


Month = Annotated[str, Field(pattern=r'^[0-9]{4}-(0[1-9]|1[0-2])$'), AfterValidator(_calendar_month)]
CategoryKey = Annotated[str, Field(pattern=r'^[0-9a-f]{32}$')]
ReviewToken = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class TargetDraft(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    category_key: CategoryKey
    source_month: Month
    target_month: Month
    currency: str = Field(pattern=r'^[A-Z]{3}$')
    amount: str = Field(max_length=20, description='Non-negative major units with at most two decimal places.')


class TargetSave(TargetDraft):
    token: ReviewToken
    confirm: bool = Field(description='Send true only after approval of the exact amount and month.')


class TargetReceipt(BaseModel):
    category_key: CategoryKey
    target_month: Month
    revision: int


class ListedTarget(TargetReceipt):
    name: str
    currency: str
    amount_cents: int


class Overrun(BaseModel):
    card_key: str
    category_key: CategoryKey
    category_id: int
    name: str
    comparable: bool
    can_plan: bool


class CurrencyReview(BaseModel):
    category_key: CategoryKey
    category_id: int
    name: str
    comparable: Literal[False] = False
    can_plan: Literal[False] = False


class TargetIndex(BaseModel):
    months: list[str]
    selected_month: str | None
    target_month: Month
    currency: str
    read_only: bool
    target_locked: bool
    overruns: list[Overrun]
    currency_reviews: list[CurrencyReview]
    targets: list[ListedTarget]


class TargetSplit(BaseModel):
    split_id: int
    transaction_id: int
    posted_on: str
    net_cents: int
    currency: str
    description: str
    flow_kind: str


class TargetEvidence(BaseModel):
    key: CategoryKey = Field(serialization_alias='category_key')
    category_id: int
    name: str
    source: Month = Field(serialization_alias='source_month')
    source_state: str
    currency: str
    source_budget: int = Field(serialization_alias='source_budget_cents')
    source_actual: int | None = Field(serialization_alias='source_actual_cents')
    splits: list[TargetSplit]


class TargetPreview(TargetEvidence):
    month: Month = Field(serialization_alias='target_month')
    amount_cents: int
    standing: int | None = Field(serialization_alias='standing_cents')
    monthly: int | None = Field(serialization_alias='monthly_cents')
    existing: int | None = Field(serialization_alias='existing_cents')
    existing_currency: str | None
    revision: int
    can_save: bool
    token: ReviewToken | None


class SavedPlan(TargetReceipt):
    source_month: Month
    source_observed_cents: int
    currency: str
    amount_cents: int
    reviewed_token: ReviewToken


class TargetResult(BaseModel):
    plan: SavedPlan
    name: str
    state: str
    compatible: bool
    actual: int | None = Field(serialization_alias='actual_cents')
    delta: int | None = Field(serialization_alias='delta_cents')
    splits: list[TargetSplit]


router = APIRouter(prefix='/api/category-targets', tags=['category targets'],
                   dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


@contextmanager
def _snapshot():
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        try:
            yield conn
        except (targets.TargetUnavailable, periods.PeriodPolicyError) as exc:
            raise HTTPException(409, str(exc)) from None


@router.get('')
def category_targets(request: Request, month: Month | None = None) -> TargetIndex:
    """List the selected Insights cards and all saved one-month targets in one snapshot."""
    if request.query_params and request.query_params.multi_items() != [('month', month)]:
        raise HTTPException(422, 'Supply at most one month and no other filters.')
    settings = get_settings()
    with _snapshot() as conn:
        context = repo_budgets.insights_context(conn, month)
        source = context['selected_month']
        if month is not None and month != source:
            raise HTTPException(404, 'Month not available in Insights.')
        upcoming = targets.next_month()
        locked = periods.is_month_locked(conn, upcoming)
        cards = context['planning_insight_cards']
        reviews = context['currency_reviews']
        keys = targets.card_keys(conn, cards, reviews)
        overruns = []
        for card in cards:
            if card['reason_code'] != 'budget_overrun':
                continue
            category_id = int(card['category_ids'][0])
            overruns.append(Overrun(
                card_key=card['card_key'], category_key=keys[category_id],
                category_id=category_id, name=card['category_name'], comparable=card['comparable'],
                can_plan=not settings.read_only and not locked and source < upcoming and card['comparable'],
            ))
        return TargetIndex(
            months=context['months'], selected_month=source or None, target_month=upcoming,
            currency=settings.home_currency, read_only=settings.read_only, target_locked=locked,
            overruns=overruns,
            currency_reviews=[CurrencyReview(category_key=keys[row['category_id']],
                                             category_id=row['category_id'], name=row['category_name'])
                              for row in reviews],
            targets=[dict(row) for row in targets.list_targets(conn)],
        )


@router.get('/{category_key}/{source_month}/spending')
def target_spending(category_key: CategoryKey, source_month: Month) -> TargetEvidence:
    """Inspect every contributing split, even when the currencies cannot be compared."""
    with _snapshot() as conn:
        shown = targets.source_evidence(conn, category_key, source_month, get_settings().home_currency)
        return TargetEvidence.model_validate(shown)


def _scope(draft: TargetDraft) -> tuple[str, str, str, str]:
    currency = get_settings().home_currency
    if draft.currency != currency:
        raise HTTPException(409, 'Review the current household currency.')
    return draft.category_key, draft.source_month, draft.target_month, currency


@router.post('/preview')
def preview_target(draft: TargetDraft) -> TargetPreview:
    """Compare a proposed amount without saving. The token identifies the current UI comparison."""
    try:
        amount = targets.parse_amount(draft.amount)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    with _snapshot() as conn:
        shown = targets.preview(conn, *_scope(draft))
        if get_settings().read_only:
            shown['token'] = None
        return TargetPreview(**shown, amount_cents=amount, can_save=shown['token'] is not None)


@router.post('/save')
def save_target(command: TargetSave) -> TargetReceipt:
    """Save or replace one target only. An identical current retry recovers the same revision."""
    settings = get_settings()
    if settings.read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    if not command.confirm:
        raise HTTPException(422, 'Explicit confirmation is required.')
    scope = _scope(command)
    try:
        with engine.write_tx(settings.db_path) as conn:
            revision = targets.save(conn, *scope, command.token, command.amount)
    except (targets.TargetUnavailable, periods.PeriodPolicyError) as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return TargetReceipt(category_key=command.category_key, target_month=command.target_month, revision=revision)


@router.get('/{category_key}/{target_month}')
def target_result(category_key: CategoryKey, target_month: Month) -> TargetResult:
    """Read the current plan and live category evidence, never a frozen close verdict."""
    with _snapshot() as conn:
        try:
            return TargetResult.model_validate(targets.result(conn, category_key, target_month))
        except targets.TargetUnavailable as exc:
            raise HTTPException(404, str(exc)) from None
