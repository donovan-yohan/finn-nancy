"""Keyed display labels. Neither operator authority nor ledger edits."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import get_settings
from ..db import engine, repo_period_policy
from ..reporting import enrichment
from .auth import require_api_token
from .authority import is_api_request
from .finance_schemas import HttpId, PositiveId
from .private_json import PrivateJSONRoute

router = APIRouter(tags=['finance'], dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


class MetadataCommand(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    operation_key: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9:._-]{0,119}$')
    expected_revision: str = Field(pattern=r'^[0-9a-f]{64}$')
    split_id: PositiveId
    action: Literal['set', 'undo']
    merchant: str | None = Field(None, min_length=1, max_length=160)
    category_id: PositiveId | None = None

    @model_validator(mode='after')
    def check_labels(self):
        labels = self.model_fields_set & {'merchant', 'category_id'}
        if (self.action == 'set') != bool(labels) or any(getattr(self, key) is None for key in labels):
            raise ValueError('Set requires labels. Undo accepts none.')
        return self


@router.get('/api/finance/transactions/{transaction_id}/metadata')
def metadata(transaction_id: HttpId, request: Request):
    if request.query_params:
        raise HTTPException(422, 'No query fields expected.')
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            return enrichment.inspect(conn, transaction_id, settings.home_currency, read_only=settings.read_only)
        except LookupError:
            raise HTTPException(404, 'Posted transaction not found.') from None


@router.post('/api/finance/transactions/{transaction_id}/metadata')
def label(transaction_id: HttpId, body: MetadataCommand, request: Request):
    if not is_api_request(request):
        raise HTTPException(401, 'Validated API client required.')
    settings = get_settings()
    if settings.read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    actor = f"api:{request.state.authority.api_client or 'legacy'}"
    try:
        with engine.write_tx(settings.db_path) as conn:
            return enrichment.record(conn, transaction_id, settings.home_currency, actor=actor,
                                     **body.model_dump(exclude_unset=True))
    except (enrichment.Conflict, repo_period_policy.PeriodPolicyError) as exc:
        raise HTTPException(409, str(exc)) from None
    except LookupError:
        raise HTTPException(409, 'Posted transaction no longer available.') from None
