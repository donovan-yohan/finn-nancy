from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..accounting.contract import FlowKind
from ..reporting.models import CloseEvidence, PeriodStatement


class ExceptionAtClose(BaseModel):
    id: int
    exception_type: str
    subject_kind: str
    subject_id: str | None
    reason: str
    amount_cents: int | None
    has_evidence: bool
    acknowledgement_id: int | None
    acknowledgement_actor: str | None
    acknowledgement_reason: str | None


class SnapshotReceipt(BaseModel):
    id: int
    cycle_number: int
    created_at: str
    created_by: str
    reason: str


class PinnedEvidence(BaseModel):
    statement: PeriodStatement
    snapshot: SnapshotReceipt
    exceptions: tuple[ExceptionAtClose, ...]


class ComparisonMonth(BaseModel):
    month: str
    income_cents: int
    net_money_out_cents: int
    close: CloseEvidence
    exceptions: tuple[ExceptionAtClose, ...]
    evidence_path: str


class MonthComparison(BaseModel):
    currency: str
    previous: ComparisonMonth
    selected: ComparisonMonth
    income_change_cents: int
    net_money_out_change_cents: int


class AgentWorkflow(BaseModel):
    start: str = Field(description="First read. It can belong to another workflow.")
    interface: Literal['json', 'form', 'multipart', 'browser']
    operations: dict[str, str] = Field(description="HTTP method and path template to task instructions.")
    verify: str
    handoff: str | None = None


class FinanceAgentHelp(BaseModel):
    guide_version: int
    guide_markdown: str
    openapi_path: str | None
    workflows: dict[str, AgentWorkflow]


class TransactionIn(BaseModel):
    # Ignoring a form's category_id would silently book an uncategorized split.
    model_config = ConfigDict(extra="forbid")

    amount_cents: int = Field(
        description=(
            "Signed integer cents. Expenses must be negative and income must be positive; "
            "validation uses the resolved category kind. Transfer categories accept either sign."
        )
    )
    posted_on: str
    description: str
    counterparty: str = ""
    category: str | None = Field(
        default=None,
        description=(
            "Existing category name. Omitted or unmatched names fall back to Uncategorized "
            "(an expense category) and the response reports category_fallback."
        ),
    )
    account_id: int | None = None
    card_last4: str | None = None
    external_id: str | None = Field(
        default=None,
        description=(
            "Stable caller-supplied idempotency key. Without one, every call creates a new transaction."
        ),
    )
    source: str = "api"
    source_confidence: float = 1.0
    notes: str = ""
    flow_kind: FlowKind = Field(
        default=FlowKind.UNKNOWN,
        description=(
            "Movement semantics independent of category. Use unknown to explicitly "
            "defer ambiguous income/refund/transfer/payment meaning to review."
        ),
    )
