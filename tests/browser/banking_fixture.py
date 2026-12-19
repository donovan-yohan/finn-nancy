"""Generated canonical composition. MockTransport only; socket egress is denied."""
from __future__ import annotations

import ipaddress
import asyncio
import json
import os
import secrets
import socket
from datetime import datetime, timezone, timedelta
from pathlib import Path

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse


def generated_banking(root: Path, origin: str):
    root.mkdir(parents=True,exist_ok=True)
    credential=root/'generated-credentials.json'
    credential.write_text(json.dumps({'client_id':secrets.token_hex(12),'secret':secrets.token_hex(24)}))
    credential.chmod(0o600)
    os.environ.update(DB_PATH=str(root/'banking.sqlite'),DATA_DIR=str(root),
        PLAID_ENABLED='true',STRICT_LOCAL_MODE='false',READ_ONLY='false',
        PLAID_CREDENTIALS_FILE=str(credential),PLAID_PRIVATE_DIR=str(root/'private'),
        PLAID_ORIGIN=origin,PLAID_COMPLETION_URI=origin+'/connections',API_TOKEN='generated-browser-finance')
    from app.config import Settings,get_settings
    Settings.model_config['env_file']=None
    get_settings.cache_clear()
    from app.db import engine,migrate
    migrate.init_db(root/'banking.sqlite')
    with engine.read_conn(root/'banking.sqlite') as conn:
        assert conn.execute('SELECT COUNT(*) FROM household_members WHERE is_active=1').fetchone()[0] == 0
    from app.web.app import create_app
    app=create_app()
    service=app.state.banking_service
    mode = {'value': 'ready'}
    failures = {'read': 0, 'bind': 0, 'sync_not_ready': 0, 'sync_failed': 0, 'sync_repair': 0,
                'hold_read': False, 'read_waiting': False}
    schedule_posts = 0
    @app.middleware('http')
    async def controlled_response(request, call_next):
        nonlocal schedule_posts
        if request.method == 'POST' and request.url.path == '/connections/data/auto-sync':
            schedule_posts += 1
        if request.method == 'GET' and request.url.path == '/connections':
            if failures['hold_read']:
                failures['read_waiting'] = True
                while failures['hold_read']:
                    await asyncio.sleep(0.01)
                failures['read_waiting'] = False
            if failures['read']:
                failures['read'] -= 1
                return JSONResponse({'detail': 'generated_read_refusal'}, status_code=503)
        if request.method == 'POST' and request.url.path == '/connections/data/bind' and failures['bind']:
            failures['bind'] -= 1
            return JSONResponse({'detail': 'generated_binding_refusal'}, status_code=409)
        return await call_next(request)
    service.enabled = lambda: mode['value'] not in {'disabled', 'local_only'}
    service.strict_local = lambda: mode['value'] in {'strict_local', 'local_only'}
    service.read_only = lambda: mode['value'] == 'read_only'
    service.auto_sync_enabled = lambda: mode['value'] != 'server_off'
    service.sync_interval_seconds = 3600
    links={}
    dispatched=[]
    def provider(request):
        body=json.loads(request.content)
        dispatched.append(request.url.path)
        assert request.url.host=='production.plaid.com'
        if request.url.path=='/link/token/create':
            index=len(links)+1
            token='generated-link-'+secrets.token_hex(16)
            links[token]={'index':index,'finished':False,'public':'generated-public-'+secrets.token_hex(16)}
            return httpx.Response(200,json={'link_token':token,
                'hosted_link_url':f'https://secure.plaid.com/hl/generated-{index}',
                'expiration':(datetime.now(timezone.utc)+timedelta(minutes=25)).isoformat()})
        if request.url.path=='/link/token/get':
            link=links[body['link_token']]
            sessions=[] if not link['finished'] else [{'link_session_id':f"generated-session-{link['index']}",
                'finished_at':datetime.now(timezone.utc).isoformat(),
                'on_success':{'public_token':link['public'],'metadata':{}},
                'results':{'item_add_results':[{'public_token':link['public']}]}}]
            return httpx.Response(200,json={'link_token':body['link_token'],'link_sessions':sessions})
        if request.url.path=='/item/public_token/exchange':
            link=next(v for v in links.values() if v['public']==body['public_token'])
            return httpx.Response(200,json={'access_token':f"generated-access-{link['index']}", 'item_id':f"generated-item-{link['index']}"})
        index=int(body['access_token'].rsplit('-',1)[1])
        if request.url.path=='/accounts/get':
            accounts = [{'account_id':f'generated-account-{index}', 'name':'Generated joint chequing',
                         'type':'depository','subtype':'checking','balances':{'iso_currency_code':'CAD'}}]
            if index == 2:
                accounts.append({**accounts[0], 'account_id':'generated-other', 'name':'Generated savings', 'subtype':'savings'})
            return httpx.Response(200, json={'accounts':accounts})
        if request.url.path=='/transactions/sync':
            assert body.get('options') == {'include_original_description': True}
            for phase, code in [('sync_failed', 'RATE_LIMIT_EXCEEDED'), ('sync_repair', 'ITEM_LOGIN_REQUIRED')]:
                if failures[phase]:
                    failures[phase] -= 1
                    return httpx.Response(400, json={'error_code':code, 'error_message':'BrowserPrivateFailureCanary'})
            if failures['sync_not_ready']:
                failures['sync_not_ready'] -= 1
                assert 'cursor' not in body
                return httpx.Response(200, json={'added': [], 'modified': [], 'removed': [],
                                                'has_more': False, 'next_cursor': ''})
            rows=[] if body.get('cursor') else [{'transaction_id':f'generated-txn-{index}',
                'account_id':f'generated-account-{index}','amount':12.34,'date':'2026-06-12',
                'iso_currency_code':'CAD','pending':False,'name':'GENERATED CAFE ORIGINAL','merchant_name':'Generated Cafe',
                'original_description':'BrowserPrivateOriginalCanary', 'merchant_entity_id':'BrowserPrivateEntityCanary',
                'counterparties':[{'name':'BrowserPrivatePartyCanary','type':'merchant'}],
                'personal_finance_category':{'primary':'FOOD_AND_DRINK','detailed':'FOOD_AND_DRINK_COFFEE',
                    'confidence_level':'VERY_HIGH','ignored':'BrowserPrivateCategoryCanary'} if index == 1 else None}]
            return httpx.Response(200,json={'added':rows,'modified':[],'removed':[],'has_more':False,'next_cursor':f'cursor-{index}'})
        if request.url.path=='/item/remove':
            return httpx.Response(200,json={'removed':True})
        raise AssertionError(request.url.path)
    service.transport=httpx.MockTransport(provider)
    @app.post('/__banking_fixture/hosted/{index}')
    def complete_hosted(index:int):
        link=next(v for v in links.values() if v['index']==index)
        link['finished']=True
        return {'status':'generated_hosted_completed'}
    @app.get('/__banking_fixture')
    def manifest():
        with engine.read_conn(service.db_path) as conn:
            return {'members':conn.execute('SELECT COUNT(*) FROM household_members WHERE is_active=1').fetchone()[0],
                'people': [dict(row) for row in conn.execute('SELECT id,name FROM household_members WHERE is_active=1 ORDER BY id')],
                'bindings': [dict(row) for row in conn.execute('SELECT account_id,included,ownership,owner_member_id,role,revision FROM v_bank_bindings ORDER BY bank_account_id')],
                'consents':conn.execute('SELECT COUNT(*) FROM bank_consents').fetchone()[0],
                'windows':conn.execute('SELECT COUNT(*) FROM bank_windows').fetchone()[0],
                'schedule_posts':schedule_posts,
                'schedules':[dict(row) for row in conn.execute('SELECT connection_id,enabled,interval_seconds,revision FROM bank_sync_schedules ORDER BY connection_id')],
                'transactions':conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0],
                'associations':conn.execute('SELECT COUNT(*) FROM bank_associations').fetchone()[0],
                'dispatched':dispatched,'failures':dict(failures),'fixture_only':True}
    @app.post('/__banking_fixture/inherited-secondary')
    def inherited_secondary():
        with engine.write_tx(service.db_path) as conn:
            deleted = conn.execute('DELETE FROM bank_sync_schedules WHERE connection_id=2')
            assert deleted.rowcount == 1
        return {'fixture_only': True}
    @app.post('/__banking_fixture/failure/{phase}')
    def failure(phase: str):
        if phase in {'read', 'bind', 'sync_not_ready', 'sync_failed', 'sync_repair'}:
            failures[phase] += 1
        elif phase == 'hold_read':
            failures['hold_read'] = True
        elif phase == 'release_read':
            failures['hold_read'] = False
        else:
            raise HTTPException(400, 'Unknown generated response boundary')
        return {'phase': phase, 'fixture_only': True}
    @app.post('/__banking_fixture/setup/{state}')
    def setup(state: str):
        if state not in {'ready', 'disabled', 'strict_local', 'read_only', 'unconfigured', 'local_only', 'server_off'}:
            raise HTTPException(400, 'Unknown generated setup state')
        mode['value'] = state
        service.credentials_file = None if state in {'unconfigured', 'local_only'} else credential
        service.private_dir = None if state == 'local_only' else root / 'private'
        service.origin = '' if state == 'local_only' else origin
        service.completion_uri = '' if state == 'local_only' else origin + '/connections'
        return {'state': state, 'fixture_only': True}
    original_connect=socket.socket.connect
    def local_connect(sock,address):
        if sock.family in (socket.AF_INET,socket.AF_INET6):
            try:
                allowed=ipaddress.ip_address(address[0]).is_loopback
            except ValueError:
                allowed=address[0]=='localhost'
            if not allowed:
                raise RuntimeError('Generated banking acceptance forbids network egress')
        return original_connect(sock,address)
    socket.socket.connect=local_connect
    return app
