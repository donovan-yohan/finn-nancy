"""Scoped Activity annotations and authenticated machine follow-up."""
from __future__ import annotations

from datetime import date
from ipaddress import ip_address
from typing import Literal
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from ...api.authority import is_api_request
from ...config import get_settings
from ...db import engine, repo_activity, repo_period_policy, views
from ..templating import templates

router = APIRouter()

FILTERS = frozenset({"q", "category_id", "account_id", "date_from", "date_to", "flow_kind", "semantic_review",
                     "month", "mode", "contributors", "triage", "cursor"})


class ReviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    activity_id: str = Field(max_length=30)
    revision: str = Field(min_length=64, max_length=64)
    month: str = Field(min_length=7, max_length=7)
    expected_event_id: int = Field(ge=0, lt=2**63)
    action: Literal["recognize", "unrecognize", "flag", "unflag", "wrong", "undo_wrong"]
    operation_key: str = Field(min_length=1, max_length=160)


def _apply(request, command):
    settings = get_settings()
    if settings.read_only:
        raise HTTPException(403, "This workspace is read-only.")
    client = request.state.authority.api_client
    actor = f"api:{client or 'legacy'}" if is_api_request(request) else "web:household"
    try:
        with engine.write_tx(settings.db_path) as conn:
            return repo_activity.review(conn, **command.model_dump(), actor=actor, home_currency=settings.home_currency)
    except (repo_activity.ReviewConflict, repo_period_policy.PeriodLockedError) as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/api/activity")
def machine_activity(month: str | None = None, mode: str = "all", contributors: str = "", triage: str = "",
                     cursor: str = "", limit: int = Query(default=50, ge=1, le=100),
                     history_before: int | None = Query(default=None, ge=1, lt=2**63)):
    settings = get_settings()
    try:
        with engine.read_conn(settings.db_path) as conn:
            conn.execute("BEGIN")
            payload = repo_activity.query(conn, home_currency=settings.home_currency, month=month if month is not None else date.today().isoformat()[:7],
                                          mode=mode, contributors=contributors, triage=triage, cursor=cursor, limit=limit,
                                          include_follow_up=triage in {"flagged", "wrong"}, history_before=history_before)
            ledger = [row for row in payload["rows"] if row["source_kind"] == "ledger"]
            views.attach_originals(conn, ledger, include_names=False)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if settings.read_only:
        for row in payload["rows"]:
            row["can_review"] = False
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post("/api/activity/review")
def machine_review(request: Request, command: ReviewCommand):
    return JSONResponse(_apply(request, command), headers={"Cache-Control": "no-store"})


def _local_origin(request):
    # Configured origin is authoritative behind a reverse proxy. Without it,
    # trust only the loopback listener supplied by the server, never Host.
    origin = get_settings().plaid_origin
    if origin:
        return origin
    if request.scope.get("scheme") != "http":
        return None
    server = request.scope.get("server")
    if not server:
        return None
    host, port = server
    try:
        address = ip_address(host)
    except ValueError:
        return None
    if not address.is_loopback or type(port) is not int or not 0 < port < 65536:
        return None
    literal = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{literal}" + (f":{port}" if port != 80 else "")


def can_browser_review(request: Request) -> bool:
    return not get_settings().read_only and bool(_local_origin(request))


async def _browser_fields(request: Request):
    if get_settings().read_only:
        raise HTTPException(403, "This workspace is read-only.")
    if not is_api_request(request):
        origin = _local_origin(request)
        if (not origin or request.headers.getlist("origin") != [origin]
                or request.headers.get("sec-fetch-site") == "cross-site"):
            raise HTTPException(403, "Trusted origin required.")
    if request.headers.get("content-type", "").partition(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "An Activity review form is required.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 8192:
            raise HTTPException(413, "Activity review form is too large.")
        raw.extend(chunk)
    try:
        pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=8)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError()
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(400, "Invalid Activity review form.") from None
    return fields


def _private_review_receipt(request, receipt):
    # Query by the committed event's subject before pagination. The signed
    # saved-view selection never needs to leave its original POST body.
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        result = repo_activity.query(conn, home_currency=settings.home_currency, month=receipt["month"],
                                     focus_activity_id=receipt["activity_id"], limit=1)
        # An exact retry acknowledges the original event, not a later row or
        # a button authorized against another household member's revision.
        rows = [row for row in result["rows"] if row["revision"] == receipt["revision"]
                and row["review_event_id"] == receipt["review_event_id"]]
        views.attach_originals(conn, [row for row in rows if row["source_kind"] == "ledger"])
    return templates.TemplateResponse(request, "activity.html", {
        "active": "activity", "brand": "finn", "review_saved": True, "transactions": rows,
        "can_review_activity": can_browser_review(request), "review_destination": "private_resume",
        "review_scope": "", "review_nonce": uuid4().hex,
    }, headers={"Cache-Control": "no-store"})


@router.post("/activity/review", response_class=HTMLResponse)
def browser_review(request: Request, fields: dict = Depends(_browser_fields)):
    scope = fields.pop("scope", "")
    destination = fields.pop("destination", "activity")
    if destination not in {"activity", "home", "private_resume"} or len(scope) > 2048:
        raise HTTPException(400, "Invalid Activity selection.")
    try:
        pairs = parse_qsl(scope, strict_parsing=True, max_num_fields=len(FILTERS))
        allowed = ({"month", "mode"} if destination == "home" else
                   set() if destination == "private_resume" else FILTERS)
        if any(key not in allowed for key, _ in pairs) or len({key for key, _ in pairs}) != len(pairs):
            raise ValueError()
        if any(key == "cursor" and not repo_activity.parse_cursor(value) for key, value in pairs):
            raise ValueError()
        command = ReviewCommand.model_validate(fields)
    except ValueError:
        raise HTTPException(400, "Invalid Activity review request.") from None
    receipt = _apply(request, command)
    if destination == "private_resume":
        return _private_review_receipt(request, receipt)
    if command.action == "wrong":
        pairs = [(key, value) for key, value in pairs if key != "contributors"]
    location = "/" if destination == "home" else "/activity"
    if pairs:
        location += "?" + urlencode(pairs)
    kind, local_id = command.activity_id.split(":")
    location += f"#{'transaction' if kind == 'ledger' else kind}-{local_id}"
    return RedirectResponse(location, status_code=303, headers={"Cache-Control": "no-store"})
