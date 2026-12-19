"""Trusted household browser UI; no access/public token is accepted from a browser."""
from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
import sqlite3
import threading
import time
from typing import Literal


from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field


from ..db import repo_period_policy
from ..api.auth import require_api_token
from ..api.authority import api_session_binding, is_api_request
from ..api.finance_schemas import HttpId, PositiveId
from ..api.private_json import PrivateJSONRoute
from ..web.routes.pwa import STATIC_DIR, static_assets_version
from ..web.templating import templates
from .client import BankingError


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

class Member(StrictBody):
    name: str

class Consent(StrictBody):
    member_id: int
    granted: bool
    version: str

class LinkStart(StrictBody):
    member_id: int
    connection_id: int | None = None

class LinkFinish(StrictBody):
    session_id: str = Field(min_length=1,max_length=100)

class Binding(StrictBody):
    connection_id: int
    provider_account_id: str
    account_id: int | None = None
    included: bool
    ownership: str
    owner_member_id: int | None = None
    role: str
    expected_revision: int
    new_name: str | None = None
    new_kind: str | None = None

class Connection(StrictBody):
    connection_id: int

class AutoSyncPreference(StrictBody):
    connection_id: PositiveId
    member_id: PositiveId
    enabled: bool
    interval_seconds: int = Field(ge=900, le=86400)
    expected_revision: int = Field(ge=0, lt=2**63)
    expected_access_revision: int = Field(ge=0, lt=2**63)
    expected_consent_id: PositiveId | None

class Decision(StrictBody):
    fingerprint: str = Field(min_length=64,max_length=64)
    operation_key: str = Field(min_length=1,max_length=180)
    action: str
    reason: str = Field(min_length=1,max_length=500)
    flow_kind: str = 'unknown'
    transaction_id: int | None = None
    acknowledge_candidates: bool = False

class Receipt(StrictBody):
    extraction_id: PositiveId
    transaction_id: PositiveId
    receipt_token: str = Field(pattern=r'^[a-f0-9]{64}$')
    operation_key: str = Field(min_length=1,max_length=180)
    reason: str = Field(min_length=1,max_length=500)


class AlertReview(StrictBody):
    expected_review_id: int = Field(ge=0, lt=2**63)
    action: Literal['confirm', 'dismiss']
    account_id: int | None = Field(default=None, gt=0, lt=2**63)
    reason: str = Field(min_length=1, max_length=500)


def build_router(service, mailbox=None):
    router = APIRouter(route_class=PrivateJSONRoute)
    # A returning browser can still have the previous cache-first worker.
    banking_script = f'/static/banking.js?v={static_assets_version(STATIC_DIR)}'
    sessions={}
    lock=threading.Lock()
    cookie='fn_banking_session'

    def schedule_client(request: Request, response: Response | None = None):
        """The CSRF session can expire independently of the client's editing grant."""
        if is_api_request(request):
            binding = api_session_binding(request)
        else:
            secure = service.origin.startswith('https://')
            name = '__Host-fn-bank-client' if secure else 'fn-bank-client'
            value = request.cookies.get(name, '')
            if not re.fullmatch('[a-f0-9]{64}', value):
                if response is None:
                    raise HTTPException(403, 'schedule_access_required')
                value = secrets.token_hex(32)
                response.set_cookie(name, value, httponly=True, secure=secure, samesite='lax',
                                    max_age=365 * 24 * 60 * 60, path='/')
            binding = 'browser:' + value
        return hashlib.sha256(('schedule-client:' + binding).encode()).hexdigest()

    def ensure_session(request, response):
        if is_api_request(request):
            return api_session_binding(request),''
        now=time.time()
        sid=request.cookies.get(cookie)
        with lock:
            for key in list(sessions):
                if sessions[key]['expires']<now:
                    del sessions[key]
            if sid not in sessions:
                if len(sessions)>=1000:
                    raise HTTPException(503,'browser_session_capacity')
                sid=secrets.token_urlsafe(32)
                sessions[sid]={'csrf':secrets.token_urlsafe(32),'expires':now+3600}
                response.set_cookie(cookie,sid,httponly=True,secure=service.origin.startswith('https://'),
                    samesite='lax',max_age=3600,path='/')
            return sid,sessions[sid]['csrf']

    def validate_browser_write(request, origin):
        if is_api_request(request):
            # Direct callers use the same workflows; Link still retains its
            # own server-minted session binding and provider verification.
            return api_session_binding(request)
        # Never derive trust from forwarded headers, Host or a caller's Referer.
        if not origin or request.headers.getlist('origin') != [origin]:
            raise HTTPException(403,'trusted_origin_required')
        sid=request.cookies.get(cookie,'')
        proofs = request.headers.getlist('x-banking-csrf')
        with lock:
            session=sessions.get(sid)
            if (not session or session['expires'] < time.time() or len(proofs) != 1
                    or not proofs[0].isascii() or not secrets.compare_digest(proofs[0], session['csrf'])):
                raise HTTPException(403,'browser_session_required')
        return sid

    def browser_write(request: Request):
        # Provider operations still require the explicitly configured origin.
        return validate_browser_write(request, service.origin)

    def local_origin(request: Request):
        origin = service.origin
        if not origin and not is_api_request(request) and request.scope.get('scheme') == 'http':
            # Only server-supplied local socket metadata can establish fallback
            # authority. request.url, Host and forwarding headers are untrusted.
            server = request.scope.get('server')
            if isinstance(server, (tuple, list)) and len(server) == 2:
                host, port = server
                try:
                    address = ipaddress.ip_address(host) if isinstance(host, str) and '%' not in host else None
                except ValueError:
                    address = None
                if address is not None and address.is_loopback and type(port) is int and 1 <= port <= 65535:
                    literal = f'[{address}]' if address.version == 6 else str(address)
                    origin = f'http://{literal}' + (f':{port}' if port != 80 else '')
        return origin

    def local_write(request: Request):
        return validate_browser_write(request, local_origin(request))

    def safe(call):
        try:
            return call()
        except (BankingError,repo_period_policy.PeriodPolicyError) as exc:
            # BankingError holds only internal codes; policy errors contain only local dates.
            if str(exc) == 'schedule_access_required':
                raise HTTPException(403, str(exc)) from None
            raise HTTPException(409,str(exc)) from None
        except sqlite3.IntegrityError:
            raise HTTPException(409,'account_or_evidence_conflict') from None

    def page(request, template, context, session=None):
        response=templates.TemplateResponse(request,template,{'active':'more','brand':'finn',
            'banking_script':banking_script,**context})
        if session is None:
            ensure_session(request,response)
        response.headers['Cache-Control']='no-store'
        response.headers['Referrer-Policy']='no-referrer'
        return response

    @router.get('/connections',response_class=HTMLResponse)
    def connections(request: Request):
        response=JSONResponse({})
        browser,_=ensure_session(request,response)
        snapshot = service.overview(browser=browser, schedule_client=schedule_client(request, response))
        rendered=page(request,'banking_connections.html',{'overview':snapshot,
            'pending_links':snapshot['pending_links']},session=browser)
        for header,value in response.raw_headers:
            if header==b'set-cookie':
                rendered.raw_headers.append((header,value))
        return rendered

    @router.get('/bank-feed',response_class=HTMLResponse)
    def bank_feed(request: Request, alerts_before: int | None = Query(None, ge=1, lt=2**63)):
        # A proxy may rewrite both Host and scheme. The browser compares its
        # actual address; only local_write authorizes the submission.
        receipt_origin = local_origin(request)
        if not service.origin and receipt_origin != f'http://{request.headers.get("host", "")}':
            receipt_origin = ''
        # Never render credentials, paths or queries from a misconfigured URL.
        if not re.fullmatch(r'https?://[a-zA-Z0-9.\[\]:_-]+', receipt_origin):
            receipt_origin = ''
        return page(request,'banking_feed.html',{'rows':service.feed(),'receipts':service.pending_receipts(),
            'receipt_origin': receipt_origin,
            'rogers':mailbox.page(alerts_before) if mailbox else None})

    @router.get('/bank-feed/{subject_id}',response_class=HTMLResponse)
    def review(request: Request,subject_id:int):
        return page(request,'banking_review.html',{'plan':safe(lambda:service.review_plan(subject_id))})

    @router.get('/connections/data/overview')
    def overview(request: Request):
        response=JSONResponse({})
        sid,csrf=ensure_session(request,response)
        snapshot = service.overview(browser=sid, schedule_client=schedule_client(request, response))
        response.body=JSONResponse({**snapshot,'csrf':csrf}).body
        response.headers['content-length']=str(len(response.body))
        response.headers['Cache-Control']='no-store'
        return response

    @router.get('/connections/data/feed')
    def feed_data():
        return JSONResponse({'rows':service.feed()},headers={'Cache-Control':'no-store'})

    @router.get('/connections/data/plan/{subject_id}')
    def plan_data(subject_id:int):
        return JSONResponse(safe(lambda:service.review_plan(subject_id)),headers={'Cache-Control':'no-store'})

    @router.post('/connections/data/member')
    def member(body:Member,_=Depends(local_write)):
        return safe(lambda:service.add_member(body.name))

    @router.post('/connections/data/member/{member_id}')
    def rename_member(member_id:int,body:Member,_=Depends(local_write)):
        return safe(lambda:service.rename_member(member_id,body.name))

    @router.post('/connections/data/consent')
    def consent(body:Consent,_=Depends(browser_write)):
        return safe(lambda:service.consent(**body.model_dump()))

    @router.post('/connections/data/link/start')
    def start(body: LinkStart, request: Request, response: Response, browser=Depends(browser_write)):
        client = schedule_client(request, response)
        return safe(lambda: service.start_link(**body.model_dump(), browser=browser, schedule_client=client))

    @router.post('/connections/data/link/finish')
    def finish(body:LinkFinish,browser=Depends(browser_write)):
        return safe(lambda:service.finish_link(body.session_id,browser=browser))

    @router.post('/connections/data/bind')
    def bind(body:Binding,_=Depends(local_write)):
        return safe(lambda:service.bind(**body.model_dump()))

    @router.post('/connections/data/accounts')
    def discover(body:Connection,_=Depends(browser_write)):
        return safe(lambda:service.discover_accounts(body.connection_id))

    @router.post('/connections/data/sync')
    def sync(body:Connection,_=Depends(browser_write)):
        return safe(lambda:service.sync(body.connection_id))

    @router.post('/connections/data/auto-sync')
    def set_auto_sync(body: AutoSyncPreference, request: Request, _=Depends(local_write)):
        client = schedule_client(request)
        return safe(lambda: service.set_auto_sync(schedule_client=client, **body.model_dump()))

    @router.post('/connections/data/disconnect')
    def disconnect(body:Connection,_=Depends(browser_write)):
        return safe(lambda:service.disconnect(body.connection_id))

    @router.post('/connections/data/decision/{subject_id}')
    def decide(subject_id:int,body:Decision,_=Depends(browser_write)):
        return safe(lambda:service.decide(subject_id,**body.model_dump()))

    keyed = [Depends(require_api_token)]

    @router.post('/connections/data/receipt')
    def receipt(body: Receipt, _=Depends(local_write)):
        return safe(lambda: service.attach_receipt(**body.model_dump()))

    def check_filters(request: Request, *allowed: str):
        params = request.query_params
        if set(params) - set(allowed) or len(params.multi_items()) != len(params):
            raise HTTPException(422, 'Unknown or repeated filter.')

    @router.get('/api/bank-feed/late-receipts', dependencies=keyed)
    def late_receipts(request: Request, after_extraction_id: HttpId | None = None):
        check_filters(request, 'after_extraction_id')
        receipts, cursor = service.pending_receipt_page(after_extraction_id or 0)
        return {'read_only': service.read_only(), 'next_after_extraction_id': cursor, 'rows': [
            {'doc_id': row['document_id'], 'sha256': row['sha256'], 'extraction_id': row['extraction_id'],
             'merchant': row['merchant'], 'posted_on': row['posted_on'], 'amount_cents': row['amount_cents'],
             'currency': row['currency'], 'detail_href': f"/api/review/documents/{row['document_id']}",
             'candidates': [{k: t[k] for k in ('id', 'can_attach', 'period_locked')} for t in row['candidates']]}
            for row in receipts
        ]}

    if mailbox is not None:
        @router.get('/api/bank-feed/alerts', dependencies=keyed)
        def alert_page(request: Request, scope: Literal['all', 'pending', 'reviewed'] = 'all',
                       before_id: HttpId | None = None):
            check_filters(request, 'scope', 'before_id')
            return mailbox.review_page(scope, before_id)

        @router.get('/api/bank-feed/alerts/{alert_id}', dependencies=keyed)
        def alert_detail(request: Request, alert_id: HttpId,
                         expected_review_id: str | None = Query(None, pattern=r'^(0|[1-9][0-9]{0,18})$')):
            check_filters(request, 'expected_review_id')
            revision = int(expected_review_id) if expected_review_id is not None else None
            if revision is not None and revision >= 2**63:
                raise HTTPException(422, 'Invalid revision.')
            page = mailbox.review_page(alert_id=alert_id, expected_review_id=revision)
            if not page['rows']:
                raise HTTPException(404, 'alert_not_found')
            return page['rows'][0]

        @router.post('/connections/data/rogers-alert/{alert_id}')
        def review_alert(alert_id: HttpId, body: AlertReview, _=Depends(local_write)):
            return safe(lambda: mailbox.decide(alert_id, **body.model_dump()))

    return router
