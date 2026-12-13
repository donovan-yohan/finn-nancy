"""Live household setup for Home, manual setup and authorized agents."""
import sqlite3
from datetime import date
from typing import Literal

from pydantic import BaseModel, computed_field

from .db import repo_budgets, repo_period_policy, repo_statement_expectations as policies

HomeState = Literal['fresh', 'resume', 'ready']


def _entry(*, active_account: bool, started: bool) -> HomeState:
    if active_account:
        return 'ready'
    return 'resume' if started else 'fresh'


def home_state(conn: sqlite3.Connection) -> HomeState:
    """The invitation depends on the household, never the displayed month's activity."""
    active = conn.execute('SELECT MAX(is_active) FROM accounts').fetchone()[0]
    return _entry(active_account=bool(active), started=active is not None or bool(repo_budgets.household_members(conn)))


class SetupStep(BaseModel):
    title: str
    status: Literal['needed', 'ready', 'waiting', 'not_required']
    ids: list[int]
    action: str
    href: str
    workflow: str
    readback: str

    @computed_field
    @property
    def count(self) -> int:
        return len(self.ids)


class StatementSetup(BaseModel):
    account_id: int
    policy_id: int | None
    configured: bool
    planned: policies.RequirementState
    expectation_id: int | None
    prepared_policy_id: int | None
    requirement: policies.RequirementState | None
    lifecycle: policies.LifecycleState | None


class SetupStatus(BaseModel):
    month: str
    read_only: bool
    locked: bool
    future: bool
    home_state: HomeState
    next_step: str | None
    steps: dict[str, SetupStep]
    statements: list[StatementSetup]


def setup_status(conn: sqlite3.Connection, month: str, *, read_only: bool) -> SetupStatus:
    """Use the caller's snapshot or own one short read transaction."""
    if month != policies.normalize_month(month):
        raise ValueError('month must be YYYY-MM')
    if conn.in_transaction:
        return _project(conn, month, read_only)
    with conn:
        conn.execute('BEGIN')
        return _project(conn, month, read_only)


def _project(conn: sqlite3.Connection, month: str, read_only: bool) -> SetupStatus:
    members = repo_budgets.household_members(conn)
    active = sorted(m['id'] for m in members if m['is_active'])
    unnamed = sorted(m['id'] for m in members if m['needs_name'])
    locked = repo_period_policy.is_month_locked(conn, month)
    future = month > date.today().isoformat()[:7]

    # Setup needs no names, identifiers from institutions, or scan of statement lines.
    accounts = conn.execute(
        """SELECT a.id, a.is_active, e.id AS expectation_id, e.policy_id, e.requirement_state, e.lifecycle_state
           FROM accounts a LEFT JOIN account_statement_expectations e
             ON e.account_id=a.id AND e.period_month=? ORDER BY a.id""", (month,),
    ).fetchall()
    rows = []
    for account in accounts:
        if not account['is_active']:
            continue
        key = account['id']
        policy = policies.policy_for_month(conn, key, month)
        rows.append(StatementSetup(
            account_id=key, policy_id=policy['id'] if policy else None,
            configured=policy is not None and policy['configuration_state'] == 'configured',
            planned=policies.requirement_for_month(policy, month) if policy else policies.RequirementState.UNCONFIGURED,
            expectation_id=account['expectation_id'], prepared_policy_id=account['policy_id'],
            requirement=account['requirement_state'], lifecycle=account['lifecycle_state'],
        ))

    unknown = [r.account_id for r in rows if not r.configured]
    prepared = [r for r in rows if r.expectation_id is not None]
    review = [r.account_id for r in prepared if r.requirement == 'unconfigured' or r.prepared_policy_id != r.policy_id]
    unprepared = [r.account_id for r in rows if r.configured and r.expectation_id is None]
    required = [r for r in rows if r.requirement == 'required']
    outstanding = [r.account_id for r in required if r.lifecycle != 'reconciled']
    manage = f'/api/manage?month={month}'
    close = f'/api/close/{month}'
    matrix = f'/close?month={month}#statement-matrix'
    policy_href = '/manage#statement-policies'
    # The month-specific editor only offers a form for an unconfigured requirement.
    missing = next((r for r in rows if not r.configured and (r.requirement or r.planned) == 'unconfigured'), None)
    if missing and not future and not locked:
        policy_href = f'/manage/accounts/{missing.account_id}/statement-policy?month={month}#policy-review'
    overview = '/connections/data/overview'
    statement_read = manage if future else close
    statement_href = policy_href if future else matrix
    statement_flow = 'manage' if future else 'close_month'
    steps = {
        'accounts': SetupStep(
            title='Active accounts', status='ready' if rows else 'needed', ids=[r.account_id for r in rows],
            action='Review accounts' if accounts or read_only else 'Add an account',
            href=f'/manage?setup_month={month}#accounts', workflow='manage', readback=manage,
        ),
        'members': SetupStep(
            title='Active household members', status='ready' if active else 'needed', ids=active,
            action='Review people' if members or read_only else 'Add a person',
            href='/connections', workflow='connections', readback=overview,
        ),
        'member_names': SetupStep(
            title='People who need names', status='needed' if unnamed else 'ready' if active else 'waiting',
            ids=unnamed, action='Review names', href='/connections', workflow='connections', readback=overview,
        ),
        'statement_policy': SetupStep(
            title='Accounts without a statement policy', status='needed' if unknown else 'ready' if rows else 'waiting',
            ids=unknown, action='Review statement policies', href=policy_href, workflow='manage', readback=manage,
        ),
        'statement_review': SetupStep(
            title='Saved requirements to check', status='needed' if review else 'ready' if prepared else 'waiting',
            ids=review, action='Compare saved requirements', href=statement_href,
            workflow=statement_flow, readback=statement_read,
        ),
        'statement_preparation': SetupStep(
            title='Planned requirements not yet saved', ids=unprepared,
            status='needed' if unprepared else 'waiting' if not rows or unknown else 'ready',
            action='Review plans' if future else 'Review the month', href=statement_href,
            workflow=statement_flow, readback=statement_read,
        ),
        'statement_evidence': SetupStep(
            title='Required statements not yet reconciled', ids=outstanding,
            status=('needed' if outstanding else 'waiting' if not rows or unknown or review or unprepared
                    else 'ready' if required else 'not_required'),
            action='Review plans' if future else 'Review statement evidence', href=statement_href,
            workflow=statement_flow, readback=statement_read,
        ),
    }
    # A suggestion for discussion, never permission to act. People are a separate goal.
    order = ('accounts', 'statement_review', 'statement_policy', 'statement_preparation',
             'statement_evidence', 'member_names', 'members')
    return SetupStatus(
        month=month, read_only=read_only, locked=locked, future=future,
        home_state=_entry(active_account=bool(rows), started=bool(members or accounts)),
        next_step=next((key for key in order if steps[key].status == 'needed'), None),
        steps=steps, statements=rows,
    )
