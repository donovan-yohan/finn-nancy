"""Complete goal replacements. Form adapters convert dollars and checkbox values first."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .finance_schemas import SQLITE_MAX_ID, PositiveId

GoalKind = Literal["payoff", "savings_target", "sinking_fund"]
GoalOwner = Literal["finn", "nancy", "shared"]


class GoalDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    kind: GoalKind
    target_cents: int = Field(gt=0, le=SQLITE_MAX_ID)
    start_month: str
    target_month: str | None
    monthly_contribution_cents: int = Field(ge=0, le=SQLITE_MAX_ID)
    linked_transaction_id: PositiveId | None
    linked_category_id: PositiveId | None
    auto_fund: bool
    priority: int = Field(ge=-SQLITE_MAX_ID - 1, le=SQLITE_MAX_ID)
    brand_owner: GoalOwner
    color: str = Field(pattern="^#[a-fA-F0-9]{6}$")
    notes: str


class CreateGoal(GoalDefinition):
    linked_incarnation: str | None = Field(pattern="^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def paired_link(self):
        if (self.linked_transaction_id is None) != (self.linked_incarnation is None):
            raise ValueError("Use the transaction ID and incarnation together.")
        return self


class ReplaceGoal(CreateGoal):
    revision: str = Field(pattern="^[0-9a-f]{64}$")
