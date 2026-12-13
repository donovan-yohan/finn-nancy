from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import re
from typing import Literal

from fastapi import Header, HTTPException

from ..config import get_settings

API_DISABLED = "API disabled: ask the household operator to provision a named API client or enable legacy access"
TokenCheck = Literal["ok", "disabled", "unauthorized"]
_CLIENT_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}')


@dataclass(frozen=True)
class ValidatedApiToken:
    client: str | None
    session_binding: str = field(repr=False)


def match_api_token(authorization: str | None) -> tuple[TokenCheck, ValidatedApiToken | None]:
    settings = get_settings()
    legacy = settings.api_token
    clients = settings.api_client_token_digests
    if not legacy and not clients:
        return 'disabled', None
    if not authorization or not authorization.startswith('Bearer '):
        return 'unauthorized', None
    token = authorization.removeprefix('Bearer ')
    token_bytes = token.encode()
    if legacy and hmac.compare_digest(token_bytes, legacy.encode()):
        # Keep the existing binding byte-for-byte for pending legacy Link sessions.
        return 'ok', ValidatedApiToken(None, 'api:' + hashlib.sha256(token_bytes).hexdigest())
    if clients and _CLIENT_TOKEN.fullmatch(token):
        digest = hashlib.sha256(token_bytes).hexdigest()
        matched_client = None
        for name, expected in clients.items():
            if hmac.compare_digest(digest, expected):
                matched_client = name
        if matched_client is not None:
            return 'ok', ValidatedApiToken(matched_client, 'api:' + digest)
    return 'unauthorized', None


def check_token(authorization: str | None) -> TokenCheck:
    return match_api_token(authorization)[0]


def require_api_token(authorization: str | None = Header(default=None)) -> None:
    status = check_token(authorization)
    if status == "disabled":
        raise HTTPException(status_code=503, detail=API_DISABLED)
    if status == "unauthorized":
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")
