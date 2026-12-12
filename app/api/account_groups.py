"""Keyed JSON access to the same saved selections and balances as Statements."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..db import engine, repo_account_groups as groups
from ..reporting import account_groups as balances
from .auth import require_api_token
from .private_json import PrivateJSONRoute


router = APIRouter(prefix='/api/account-groups', tags=['account groups'],
                   dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)
GroupId = Annotated[str, Path(pattern=r'^[a-f0-9]{32}$')]


class CreateGroup(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    name: str = Field(min_length=1, max_length=groups.MAX_NAME_LENGTH)
    member_keys: list[str] = Field(min_length=1, max_length=groups.MAX_MEMBERS)


class GroupRevision(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    revision: int = Field(gt=0)


class ReplaceGroup(CreateGroup, GroupRevision):
    """The full replacement, not a patch."""


@dataclass(frozen=True)
class GroupDefinition:
    id: str
    name: str
    revision: int
    member_keys: tuple[str, ...]


def _definition(group: groups.Group) -> GroupDefinition:
    return GroupDefinition(group.id, group.name, group.revision, tuple(m.key for m in group.members))


@dataclass(frozen=True)
class AccountGroupIndex:
    read_only: bool
    accounts: tuple[groups.Member, ...]
    groups: tuple[GroupDefinition, ...]


@dataclass(frozen=True)
class StatementBalance(balances.BalanceRow):
    review_path: str | None = None


@dataclass(frozen=True)
class AccountGroupReport:
    group: GroupDefinition
    through: date
    home_currency: str
    member_count: int
    available_count: int
    coverage: Literal['complete', 'partial', 'unavailable']
    rows: tuple[StatementBalance, ...]
    totals: tuple[balances.CurrencyTotal, ...]


@dataclass(frozen=True)
class AccountGroupReceipt:
    status: Literal['created', 'replaced', 'removed']
    group: GroupDefinition


def _group(conn, group_id: str) -> groups.Group:
    group = groups.get_group(conn, group_id)
    if group is None:
        raise HTTPException(404, 'Account group not found.')
    return group


@router.get('')
def account_group_index() -> AccountGroupIndex:
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        return AccountGroupIndex(settings.read_only, groups.list_accounts(conn),
                                 tuple(_definition(g) for g in groups.list_groups(conn)))


@router.get('/{group_id}')
def account_group_report(request: Request, group_id: GroupId, through: str | None = None) -> AccountGroupReport:
    """Current membership with statement balances through YYYY-MM-DD (default today)."""
    today = date.today()
    try:
        cutoff = today if through is None else date.fromisoformat(through)
        if (through is not None and through != cutoff.isoformat()) or cutoff > today:
            raise ValueError
        if set(request.query_params) - {'through'} or len(request.query_params.getlist('through')) > 1:
            raise ValueError
    except ValueError:
        raise HTTPException(400, 'Use only through=YYYY-MM-DD on or before today.') from None
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        report = balances.report(conn, _group(conn, group_id), through=cutoff, home_currency=settings.home_currency)
    rows = tuple(StatementBalance(
        row.member, row.reason, row.asof_date, row.source_document_id, row.signed_cents,
        request.app.url_path_for('statement_review', doc_id=str(row.source_document_id))
        if row.source_document_id is not None else None,
    ) for row in report.rows)
    if not report.available_count:
        coverage = 'unavailable'
    elif report.available_count < report.member_count:
        coverage = 'partial'
    else:
        coverage = 'complete'
    return AccountGroupReport(
        _definition(report.group), report.through, settings.home_currency,
        report.member_count, report.available_count, coverage, rows, report.totals,
    )


@contextmanager
def _change():
    settings = get_settings()
    if settings.read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    try:
        with engine.write_tx(settings.db_path) as conn:
            yield conn
    except groups.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    except groups.InvalidSelection as exc:
        raise HTTPException(422, str(exc)) from None
    except ValueError:
        raise HTTPException(422, 'Use a nonempty printable account group name.') from None


@router.post('', status_code=201)
def create_account_group(body: CreateGroup) -> AccountGroupReceipt:
    with _change() as conn:
        group_id = groups.create(conn, body.name, body.member_keys)
        return AccountGroupReceipt('created', _definition(_group(conn, group_id)))


@router.post('/{group_id}')
def replace_account_group(group_id: GroupId, body: ReplaceGroup) -> AccountGroupReceipt:
    with _change() as conn:
        _group(conn, group_id)
        groups.update(conn, group_id, body.revision, body.name, body.member_keys)
        return AccountGroupReceipt('replaced', _definition(_group(conn, group_id)))


@router.post('/{group_id}/remove')
def remove_account_group(group_id: GroupId, body: GroupRevision) -> AccountGroupReceipt:
    with _change() as conn:
        group = _group(conn, group_id)
        groups.remove(conn, group_id, body.revision)
        return AccountGroupReceipt('removed', _definition(group))
