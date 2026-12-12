"""Wire shapes for shared Activity filters. Domain checks stay in repo_activity_views."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, with_config
from typing_extensions import NotRequired, TypedDict

from ..accounting.contract import FlowKind
from .finance_schemas import PositiveId

ViewId = Annotated[str, Field(pattern=r'^[0-9a-f]{32}$')]
ViewName = Annotated[str, Field(min_length=1, max_length=80)]
Confirmation = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


@with_config(ConfigDict(extra='forbid'))
class ViewFilters(TypedDict, total=False):
    q: Annotated[str, Field(max_length=500)]
    account_id: Annotated[str, Field(max_length=19)]
    category_id: Annotated[str, Field(max_length=19)]
    date_from: Annotated[str, Field(max_length=10)]
    date_to: Annotated[str, Field(max_length=10)]
    flow_kind: FlowKind | Literal['']
    report_bucket: Literal['income', 'expense', '']
    category_resolution: Literal['accepted', '']
    semantic_review: Literal['1', '']


class PreviewView(BaseModel):
    model_config = ConfigDict(extra='forbid')
    filters: ViewFilters


Selection = Literal['all', 'confirmed', 'flagged', 'wrong']


class ActivitySearch(PreviewView):
    selection: Selection = 'all'
    cursor: Annotated[str, Field(max_length=128, pattern=r'^[0-9a-z:.\-]*$')] = ''


class CreateView(PreviewView):
    name: ViewName
    confirmation: Confirmation


class DeleteView(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: PositiveId


class RenameView(DeleteView):
    name: ViewName


class ViewPreview(PreviewView):
    scope: Literal['household']
    labels: dict[Literal['account_id', 'category_id'], str]
    confirmation: Confirmation


class ViewSummary(BaseModel):
    id: ViewId
    name: str
    revision: int


class ViewDeleted(BaseModel):
    id: ViewId
    revision: int
    deleted: Literal[True]


class FilterChoice(BaseModel):
    id: int
    name: str


class ViewIndex(BaseModel):
    scope: Literal['household']
    can_manage: bool
    views: list[ViewSummary]
    accounts: list[FilterChoice]
    categories: list[FilterChoice]
    flow_kinds: list[FlowKind]


class Original(TypedDict):
    id: int
    kind: str
    original_name: str
    original_href: str | None


class ViewRow(TypedDict):
    id: int
    posted_on: str
    account_name: str | None
    currency: str | None
    description: str
    amount_cents: int
    flow_kind: str
    categories: str | None
    semantic_status: str
    semantic_reason: NotRequired[str | None]
    counterparty: NotRequired[str | None]
    originals: NotRequired[list[Original]]


class AccountingRow(ViewRow):
    accepted_category_amount_cents: int | None


class SourceRef(TypedDict):
    kind: Literal['ledger', 'statement', 'plaid']
    id: int
    href: str
    original_href: NotRequired[str | None]
    changed: NotRequired[bool]


class ActivitySuggestion(TypedDict):
    kind: Literal['match', 'category']
    reason: str
    activity_id: NotRequired[str]
    href: NotRequired[str]
    category_id: NotRequired[int]
    label: NotRequired[str]
    claim_ids: NotRequired[list[int]]


class ActivityRow(ViewRow):
    activity_id: str
    source_kind: Literal['ledger', 'statement', 'plaid']
    account_id: int | None
    revision: str
    review_event_id: int
    recognized: bool
    flagged: bool
    wrong: bool
    confirmed: bool
    can_review: bool
    source_chips: list[str]
    source_refs: list[SourceRef]
    contribution_cents: int | None
    contribution_reason: str
    suggestions: list[ActivitySuggestion]


class ViewPage(BaseModel):
    filters: ViewFilters
    next_cursor: str


class ActivityResults(ViewPage):
    projection: Literal['activity']
    rows: list[ActivityRow]
    spending_cents: int
    contributor_count: int
    currency: str


class AccountingResults(ViewPage):
    projection: Literal['accounting']
    rows: list[AccountingRow]


class ActivityPage(ActivityResults):
    view: ViewSummary


class AccountingPage(AccountingResults):
    view: ViewSummary


class ActivitySearchPage(ActivityResults):
    selection: Selection


class AccountingSearchPage(AccountingResults):
    selection: Literal['all']
