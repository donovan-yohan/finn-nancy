"""Keyed Bank feed journeys on generated evidence, with no workers or provider."""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_period_policy, repo_rogers_alerts as alerts
from tests.test_household_onboarding_review_regressions import ListenerScope
from tests.test_review_api import _get, _path, _snapshot, keyed  # noqa: F401 - fixture reuse
from tests.test_rogers_alert_repository import sample


@pytest.fixture(autouse=True)
def no_dispatch(keyed, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('Feed inspection must stay local')

    monkeypatch.setattr(keyed.app.state.banking_service, '_post', unexpected)
    monkeypatch.setattr(keyed.app.state.rogers_mailbox, 'connect', unexpected)


def _feed(client):
    workflow = client.get('/api/help').raise_for_status().json()['workflows']['bank_feed']
    assert workflow['start'] == 'GET /connections/data/feed'
    assert 'rows' in _get(client, _path(workflow, workflow['start']))
    return workflow


def _seed_alerts(client, db, monkeypatch, count=1):
    mailbox = client.app.state.rogers_mailbox
    source = 'b' * 64
    with engine.write_tx(db) as conn:
        account = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Test card','credit','CAD')").lastrowid
        for n in range(count):
            alerts.advance(conn, source, (1, n) if n else None, (1, n + 1),
                           alert=sample(message_key=f'{n:064x}'))
    monkeypatch.setenv('EMAIL_ALERTS_ENABLED', 'true')
    monkeypatch.setenv('EMAIL_ALERTS_CONFIG_FILE', '/unused')
    get_settings.cache_clear()
    intake = SimpleNamespace(source_key=source, card_accounts={'0123': account})
    monkeypatch.setattr(mailbox, '_config', lambda _: ([intake], 'private-sentinel'))
    return intake, account


def test_paged_alert_choices_and_exact_decision(keyed, app_env, monkeypatch):
    intake, account = _seed_alerts(keyed, app_env, monkeypatch, alerts.PAGE_SIZE + 1)
    workflow = _feed(keyed)
    queue = _path(workflow, 'GET /api/bank-feed/alerts')
    assert 'before_id' in workflow['operations']['GET ' + queue]
    before = _snapshot(app_env)
    page = _get(keyed, queue + '?scope=pending')
    assert len(page['rows']) == alerts.PAGE_SIZE and page['next_before_id'] == page['rows'][-1]['id']
    older = _get(keyed, queue + f"?scope=pending&before_id={page['next_before_id']}")
    row, = older['rows']
    assert older['next_before_id'] is None and row['id'] < page['next_before_id']
    detail = _path(workflow, 'GET /api/bank-feed/alerts/{alert_id}', alert_id=row['id'])
    assert row['detail_href'] == detail and _get(keyed, detail) == row
    assert row['authorized_on'] == '2026-04-05' and row['amount_cents'] == -765 and row['currency'] == 'CAD'
    assert row['actions'] == ['confirm', 'dismiss'] and row['expected_review_id'] == 0
    assert row['suggested_account_id'] == account and row['suggested_account'] == 'Test card'
    browser = TestClient(keyed.app)
    html = browser.get('/bank-feed?alerts_before=' + str(page['next_before_id'])).text
    assert f'data-alert="{row["id"]}" data-review="0" data-account="{account}"' in html
    assert browser.get(queue).status_code == browser.get(detail).status_code == 401
    for needle in (intake.source_key, '0' * 64, 'message_key', 'source_key', 'card_last4', 'uid_validity'):
        assert needle not in json.dumps([page, row])
    assert _snapshot(app_env) == before
    operation = 'POST /connections/data/rogers-alert/{alert_id}'
    for name in ('expected_review_id', 'action', 'reason', 'account_id'):
        assert name in workflow['operations'][operation]
    url = _path(workflow, operation, alert_id=row['id'])
    body = {'expected_review_id': row['expected_review_id'], 'action': 'confirm',
            'reason': 'Verified mapping', 'account_id': row['suggested_account_id']}
    assert keyed.post(url, json=body).status_code == 200
    confirmed = _get(keyed, detail)
    assert confirmed['review_id'] == confirmed['expected_review_id'] > 0
    assert confirmed['decision'] == 'confirm' and confirmed['reviewed_account_id'] == account
    assert confirmed['reason'] == body['reason'] and confirmed['previous_id'] is None
    assert _get(keyed, queue + '?scope=reviewed')['rows'] == [confirmed]
    after = _snapshot(app_env)
    assert keyed.post(url, json=body).json()['review_id'] == confirmed['review_id']
    dismiss = {'action': 'dismiss', 'expected_review_id': 0, 'reason': 'Not a posted purchase'}
    assert keyed.post(url, json=dismiss).json()['detail'] == 'stale_alert_review'
    assert _snapshot(app_env) == after
    dismiss['expected_review_id'] = confirmed['review_id']
    assert keyed.post(url, json=dismiss).status_code == 200
    latest = _get(keyed, detail + '?expected_review_id=0')
    assert latest['decision'] == 'dismiss' and latest['reviewed_account_id'] is None
    assert latest['previous_id'] == confirmed['review_id'] and latest['reason'] == dismiss['reason']
    assert latest['review_at_revision'] == {**body, 'review_id': confirmed['review_id']}
    assert _get(keyed, page['rows'][0]['detail_href'] + '?expected_review_id=0')['review_at_revision'] is None
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT COUNT(*) FROM rogers_alert_reviews').fetchone()[0] == 2
        assert [s for s in conn.iterdump() if 'rogers_alert_reviews' not in s] == [
            s for s in before if 'rogers_alert_reviews' not in s]


def test_alert_refusals_do_not_write(keyed, app_env, monkeypatch):
    intake, account = _seed_alerts(keyed, app_env, monkeypatch)
    workflow = _feed(keyed)
    queue = _path(workflow, 'GET /api/bank-feed/alerts')
    row, = _get(keyed, queue)['rows']
    href = row['detail_href']
    url = _path(workflow, 'POST /connections/data/rogers-alert/{alert_id}', alert_id=row['id'])
    confirm = {'action': 'confirm', 'expected_review_id': 0, 'account_id': account, 'reason': 'Checked'}
    dismiss = {'action': 'dismiss', 'expected_review_id': 0, 'reason': 'Checked'}
    before = _snapshot(app_env)
    for path in (queue + '?before_id=0', queue + '?scope=pending&scope=all', queue + '?other=1',
                 href + '?expected_review_id=-1', href + '?expected_review_id=0&expected_review_id=1'):
        assert keyed.get(path).status_code == 422
    assert keyed.get(queue + '/999999').status_code == 404
    for raw in ('{"action":"confirm","action":"dismiss","expected_review_id":0,"reason":"private-sentinel"}',
                json.dumps(dict(dismiss, unexpected='private-sentinel'))):
        refused = keyed.post(url, headers={'Content-Type': 'application/json'}, content=raw)
        assert refused.status_code == 422 and 'private-sentinel' not in refused.text
        assert refused.headers['Cache-Control'] == 'no-store'
    assert keyed.post(url, json=dict(dismiss, account_id=account)).status_code == 409
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert _get(keyed, queue)['read_only'] and _get(keyed, href)['read_only']
    assert _get(keyed, href)['actions'] == []
    assert keyed.post(url, json=confirm).json()['detail'] == 'read_only'
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    intake.source_key = 'c' * 64  # Same card suffix, unrelated intake.
    unmapped = _get(keyed, href)
    assert unmapped['actions'] == ['dismiss'] and unmapped['suggested_account_id'] is None
    assert keyed.post(url, json=confirm).json()['detail'] == 'alert_account_changed'
    assert _snapshot(app_env) == before
    monkeypatch.setenv('EMAIL_ALERTS_ENABLED', 'false')
    get_settings.cache_clear()
    assert _get(keyed, href) == unmapped
    with engine.write_tx(app_env) as conn:
        repo_period_policy.close_period(conn, '2026-04', snapshot={'generated': True}, exceptions=[],
                                        actor='generated-test', reason='Generated close', operation_key='test-close')
    closed = _snapshot(app_env)
    locked = _get(keyed, href)
    assert locked['period_locked'] and not locked['actions']
    assert keyed.post(url, json=dismiss).status_code == 409
    assert _snapshot(app_env) == closed


def test_late_receipt_follows_guarded_document_review(keyed, app_env, make_jpeg, fake_llm, monkeypatch):
    from tests.test_receipt_decisions import _purchase, _stage

    tid = _purchase(app_env)
    raw = make_jpeg()
    old = _stage(keyed, app_env, raw, fake_llm)
    workflow = _feed(keyed)
    queue = _path(workflow, 'GET /api/bank-feed/late-receipts')
    for name in ('review_documents', 'detail_href', 'receipt_token', 'after_extraction_id'):
        assert name in workflow['operations']['GET ' + queue]
    assert TestClient(keyed.app).get(queue).status_code == 401
    before = _snapshot(app_env)
    row, = _get(keyed, queue)['rows']
    assert row['doc_id'] == old['doc_id'] and row['extraction_id'] == old['extraction']['id']
    assert row['sha256'] == old['sha256'] and row['amount_cents'] == -1728 and row['currency'] == 'CAD'
    review = keyed.get('/api/help').json()['workflows']['review_documents']
    href = _path(review, 'GET /api/review/documents/{doc_id}', doc_id=row['doc_id'])
    assert row['detail_href'] == href and _get(keyed, href) == old and old['receipt_token']
    assert _snapshot(app_env) == before
    current = _stage(keyed, app_env, raw, fake_llm)
    pending, = _get(keyed, queue)['rows']
    assert pending['extraction_id'] == current['extraction']['id'] != row['extraction_id']
    assert _get(keyed, queue + f"?after_extraction_id={row['extraction_id']}")['rows'] == [pending]
    detail = _get(keyed, pending['detail_href'])
    target, = detail['candidates']
    assert target['id'] == tid
    action = _path(review, 'POST /review/{extraction_id}/attach', extraction_id=pending['extraction_id'])
    form = {'transaction_id': target['id'], 'reason': 'Same purchase', 'receipt_token': detail['receipt_token']}
    before = _snapshot(app_env)
    assert keyed.post(action, data=dict(form, receipt_token=old['receipt_token'])).status_code == 409
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert _get(keyed, queue)['read_only'] and keyed.post(action, data=form).status_code == 403
    assert not _get(keyed, queue)['rows'][0]['candidates'][0]['can_attach']
    assert not _get(keyed, href)['candidates'][0]['can_attach']
    assert 'Attach receipt evidence' not in TestClient(keyed.app).get('/bank-feed').text
    assert _snapshot(app_env) == before
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    assert keyed.post(action, data=form).status_code == 303
    settled = _get(keyed, href)
    assert settled['extraction']['id'] == pending['extraction_id'] and settled['extraction']['transaction_id'] == tid
    assert settled['attachment'] == {'transaction_id': tid, 'reason': form['reason']}
    assert settled['receipt_token'] is None and _get(keyed, queue)['rows'] == []
    assert keyed.get(settled['original_href']).content == raw
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT COUNT(*) FROM transactions WHERE source_document_id=?', (row['doc_id'],)).fetchone()[0] == 0


@pytest.mark.parametrize('closed_month', ['2031-04', '2031-05'])
def test_late_receipt_choices_follow_both_periods(keyed, app_env, make_jpeg, fake_llm, closed_month):
    from app.db import repo_ledger
    from tests.test_receipt_decisions import _purchase, _stage

    may = _purchase(app_env)
    with engine.write_tx(app_env) as conn:
        account = conn.execute('SELECT account_id FROM transactions WHERE id=?', (may,)).fetchone()[0]
        april = repo_ledger.insert_transaction(
            conn, account_id=account, posted_on='2031-04-30', amount_cents=-1728, flow_kind='purchase',
            description='Generated April', counterparty='Generated April', source='statement',
            external_id='generated:april', source_document_id=None, source_confidence=1.0)
        repo_ledger.insert_split(conn, transaction_id=april, category_id=repo_ledger.ensure_uncategorized(conn),
                                 amount_cents=-1728)
    raw = make_jpeg()
    workflow = _feed(keyed)
    queue = _path(workflow, 'GET /api/bank-feed/late-receipts')
    held = _stage(keyed, app_env, raw, fake_llm, day='2031-05-01')
    review = keyed.get('/api/help').json()['workflows']['review_documents']
    action = _path(review, 'POST /review/{extraction_id}/attach', extraction_id=held['extraction']['id'])
    form = {'receipt_token': held['receipt_token'], 'transaction_id': april, 'reason': 'Same purchase'}
    with engine.write_tx(app_env) as conn:
        repo_period_policy.close_period(conn, closed_month, snapshot={'generated': True}, exceptions=[],
                                        actor='generated-test', reason='Generated close', operation_key='test-close')
    before = _snapshot(app_env)
    refused = keyed.post(action, data=form)
    assert refused.status_code == 409 and closed_month in refused.text
    row, = _get(keyed, queue)['rows']
    detail = _get(keyed, row['detail_href'])
    browser = TestClient(ListenerScope(keyed.app), base_url='http://127.0.0.1:8080')
    for path in ('/bank-feed', '/review'):
        html = browser.get(path).raise_for_status().text
        assert 'Generated April' in html and 'Closed period' in html
        assert f'<option value="{april}">2031-04-30' not in html
        assert f'<option value="{april}">#{april} · 2031-04-30' not in html
        assert ('Attach receipt evidence' in html) == (closed_month == '2031-04')
    assert 'can_attach' in workflow['operations']['GET ' + queue]
    assert row['candidates'] == [
        {'id': april, 'can_attach': False, 'period_locked': True},
        {'id': may, 'can_attach': closed_month == '2031-04', 'period_locked': closed_month == '2031-05'},
    ]
    assert [{k: t[k] for k in ('id', 'can_attach', 'period_locked')} for t in detail['candidates']] == row['candidates']
    assert _snapshot(app_env) == before
    if closed_month == '2031-04':
        target, = [t for t in detail['candidates'] if t['can_attach']]
        assert keyed.post(action, data=dict(form, transaction_id=target['id'])).status_code == 303
        settled = _get(keyed, row['detail_href'])
        assert settled['attachment'] == {'transaction_id': may, 'reason': form['reason']}
        assert settled['extraction']['review_status'] == 'approved'
        assert keyed.get(settled['original_href']).content == raw
        assert not _get(keyed, queue)['rows']


@pytest.mark.parametrize('host, listener_host, local', [
    ('127.0.0.1', '127.0.0.1', True),
    ('192.0.2.1', '192.0.2.1', False),
    ('localhost', '127.0.0.1', False),
])
def test_browser_receipt_attachment_requires_local_authority(
    keyed, app_env, make_jpeg, fake_llm, monkeypatch, host, listener_host, local,
):
    from tests.test_receipt_decisions import _purchase, _stage

    monkeypatch.setattr(keyed.app.state.banking_service, 'origin', '')
    tid = _purchase(app_env)
    detail = _stage(keyed, app_env, make_jpeg(), fake_llm)
    endpoint = '/connections/data/receipt'
    origin = f'http://{host}:8080'
    listener = ListenerScope(keyed.app, server=(listener_host, 8080))
    browser = TestClient(listener, base_url=origin)
    before = _snapshot(app_env)
    page = browser.get('/bank-feed').raise_for_status().text
    assert detail['original_href'] in page and 'Generated Books' in page
    assert ('Attach receipt evidence' in page) == local
    assert (detail['receipt_token'] in page) == local
    csrf = browser.get('/connections/data/overview').raise_for_status().json()['csrf']
    headers = {'Origin': origin, 'X-Banking-CSRF': csrf}
    body = {'extraction_id': detail['extraction']['id'], 'transaction_id': tid,
            'receipt_token': detail['receipt_token'], 'reason': 'Same purchase',
            'operation_key': 'generated-local-attachment'}
    if not local:
        assert browser.post(endpoint, json=body, headers=headers).status_code == 403
        assert _snapshot(app_env) == before
        return
    assert browser.post(endpoint, json=body, headers={'Origin': origin}).status_code == 403
    assert _snapshot(app_env) == before
    result = browser.post(endpoint, json=body, headers=headers)
    assert result.status_code == 200
    assert result.json() == {'status': 'attached', 'transaction_id': tid}
    settled = _get(keyed, f"/api/review/documents/{detail['doc_id']}")
    assert settled['attachment'] == {'transaction_id': tid, 'reason': body['reason']}
    assert settled['sha256'] == detail['sha256'] and settled['extraction']['id'] == body['extraction_id']
    assert 'Attach receipt evidence' not in browser.get('/bank-feed').text


@pytest.mark.parametrize('address', ['default', 'configured', 'other-host', 'other-scheme', 'other-port', 'cached'])
def test_bank_feed_receipt_in_chromium(keyed, app_env, make_jpeg, fake_llm, tmp_path, monkeypatch, address):
    from fastapi.responses import Response
    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server
    from tests.test_receipt_decisions import _purchase, _stage

    # Warm the real worker with a script that predates receipt templates.
    warming = address == 'cached'

    async def serve(scope, receive, send):
        if warming and scope['path'] == '/static/banking.js':
            return await Response('window.oldBanking=true;', media_type='application/javascript')(scope, receive, send)
        await keyed.app(scope, receive, send)

    monkeypatch.setattr('app.web.app.create_app', lambda: serve)
    tid = _purchase(app_env)
    detail = _stage(keyed, app_env, make_jpeg(), fake_llm)
    before = _snapshot(app_env)
    with _server() as origin, _browser(tmp_path) as tab:
        configured = {'default': '', 'cached': '', 'configured': origin, 'other-host': 'https://finance.example.test',
                      'other-scheme': origin.replace('http:', 'https:'), 'other-port': 'http://127.0.0.1'}
        monkeypatch.setattr(keyed.app.state.banking_service, 'origin', configured[address])
        if warming:
            tab.call('Page.navigate', url=origin + '/upload')
            tab.until("location.pathname === '/upload' && !!navigator.serviceWorker.controller")
            assert tab.evaluate("fetch('/static/banking.js').then(r => r.text())") == 'window.oldBanking=true;'
            tab.until("caches.match('/static/banking.js').then(Boolean)")
            warming = False
        tab.call('Page.navigate', url=origin + '/bank-feed')
        tab.until("document.readyState === 'complete' && !!document.querySelector('.banking-late-receipts')")
        if address == 'cached':
            assert tab.evaluate('!!navigator.serviceWorker.controller')
            assert tab.evaluate("caches.match('/static/banking.js').then(r => r.text())") == 'window.oldBanking=true;'
            assert not tab.evaluate('!!window.oldBanking')
        if address.startswith('other-'):
            assert not tab.evaluate("!!document.querySelector('.banking-receipt')")
            assert tab.evaluate("document.querySelector('.banking-late-receipts').innerText.includes('Generated Books')")
            assert _snapshot(app_env) == before
            return
        assert tab.evaluate("document.querySelector('.banking-receipt select').value") == ''
        tab.evaluate(f"document.querySelector('.banking-receipt select').value = '{tid}'")
        tab.evaluate("document.querySelector('.banking-receipt textarea').value = 'Same purchase'")
        # Hold the initial settings read; neither the receipt nor the review can
        # be confirmed yet. Continue through the real request and reload.
        tab.evaluate("""(() => {
            const original = window.fetch;
            window.fetch = async (url, options) => {
                if (url === '/connections/data/overview') {
                    await new Promise(resolve => { window.releaseOverview = resolve; });
                }
                return original(url, options);
            };
        })()""")
        tab.until("!document.getAnimations().some(a => a.id === 'fn-presence')")
        tab.click("document.querySelector('.banking-receipt button')")
        tab.until("!!window.releaseOverview")
        assert tab.evaluate("document.querySelector('.banking-receipt button').dataset.fnMotion") == 'pending'
        assert _snapshot(app_env) == before
        tab.evaluate("window.releaseOverview()")
        tab.until("""document.readyState === 'complete' && !!document.querySelector('[data-banking]') &&
            (!document.querySelector('.banking-receipt') || !!document.querySelector('#banking-error:not([hidden])'))""")
        assert not tab.evaluate("document.querySelector('#banking-error:not([hidden])')?.textContent")
        assert not tab.evaluate("!!document.querySelector('.banking-receipt')")
        assert tab.evaluate("document.querySelector('[data-banking] h1').dataset.fnMotion") == 'accepted'
    settled = _get(keyed, f"/api/review/documents/{detail['doc_id']}")
    assert settled['attachment'] == {'transaction_id': tid, 'reason': 'Same purchase'}
    assert settled['extraction']['id'] == detail['extraction']['id'] and settled['sha256'] == detail['sha256']


def test_receipt_submission_respects_configured_origin(keyed, app_env, make_jpeg, fake_llm, monkeypatch):
    from tests.test_receipt_decisions import _purchase, _stage

    configured = 'https://finance.example.test'
    monkeypatch.setattr(keyed.app.state.banking_service, 'origin', configured)
    tid = _purchase(app_env)
    detail = _stage(keyed, app_env, make_jpeg(), fake_llm)
    endpoint = '/connections/data/receipt'
    before = _snapshot(app_env)
    for address in ('http://127.0.0.1:8080', 'https://other.example.test', configured):
        browser = TestClient(ListenerScope(keyed.app), base_url=address)
        page = browser.get('/bank-feed').raise_for_status().text
        assert detail['original_href'] in page and 'Generated Books' in page

        csrf = browser.get('/connections/data/overview').raise_for_status().json()['csrf']
        body = {'extraction_id': detail['extraction']['id'], 'transaction_id': tid,
                'receipt_token': detail['receipt_token'], 'reason': 'Same purchase',
                'operation_key': 'generated-configured-attachment'}
        result = browser.post(endpoint, json=body, headers={'Origin': address, 'X-Banking-CSRF': csrf})
        if address != configured:
            assert result.status_code == 403 and result.json()['detail'] == 'trusted_origin_required'
            assert _snapshot(app_env) == before
        else:
            assert result.status_code == 200
    settled = _get(keyed, f"/api/review/documents/{detail['doc_id']}")
    assert settled['attachment'] == {'transaction_id': tid, 'reason': 'Same purchase'}


def test_feed_attachment_requires_current_original_and_extraction(keyed, app_env, make_jpeg, fake_llm):
    from tests.test_receipt_decisions import _purchase, _stage

    workflow = _feed(keyed)
    queue = _path(workflow, 'GET /api/bank-feed/late-receipts')
    url = _path(workflow, 'POST /connections/data/receipt')
    tid = _purchase(app_env)
    raw = make_jpeg()
    old = _stage(keyed, app_env, raw, fake_llm)
    held = {'extraction_id': old['extraction']['id'], 'transaction_id': tid,
            'operation_key': 'generated-attachment', 'reason': 'Reviewed same purchase'}
    current = _stage(keyed, app_env, raw, fake_llm)
    before = _snapshot(app_env)
    assert keyed.post(url, json=held).status_code == 422
    assert keyed.post(url, json=dict(held, receipt_token=old['receipt_token'])).status_code == 409
    body = dict(held, extraction_id=current['extraction']['id'], receipt_token=current['receipt_token'])
    assert keyed.post(url, json=dict(body, receipt_token=old['receipt_token'])).status_code == 409
    assert 'receipt_token' in workflow['operations']['POST ' + url]
    assert _snapshot(app_env) == before
    html = TestClient(ListenerScope(keyed.app), base_url='http://127.0.0.1:8080').get('/bank-feed').text
    assert current['original_href'] in html and current['receipt_token'] in html
    assert old['receipt_token'] not in html
    row, = _get(keyed, queue)['rows']
    assert row['candidates'] == [{'id': tid, 'can_attach': True, 'period_locked': False}]
    assert keyed.post(url, json=body).json() == {'status': 'attached', 'transaction_id': tid}
    after = _snapshot(app_env)
    assert keyed.post(url, json=body).status_code == 200
    assert keyed.post(url, json=dict(body, reason='Different')).status_code == 409
    settled = _get(keyed, row['detail_href'])
    assert settled['extraction']['id'] == body['extraction_id']
    assert settled['attachment'] == {'transaction_id': tid, 'reason': body['reason']}
    assert keyed.get(settled['original_href']).content == raw
    assert _snapshot(app_env) == after


def test_connections_recover_only_bound_link_and_current_consent(keyed, app_env, monkeypatch):
    import hashlib
    from uuid import uuid4

    from app.api.auth import match_api_token

    workflow = keyed.get('/api/help').json()['workflows']['connections']
    overview = _path(workflow, workflow['start'])
    member = keyed.post(_path(workflow, 'POST /connections/data/member'),
                        json={'name': 'Generated Avery'}).raise_for_status().json()['member_id']
    consent = _path(workflow, 'POST /connections/data/consent')
    version = _get(keyed, overview)['consent_version']
    body = {'version': version, 'member_id': member, 'granted': True}
    assert keyed.post(consent, json=body).status_code == 200
    _, identity = match_api_token(keyed.headers['Authorization'])
    bound = hashlib.sha256(identity.session_binding.encode()).hexdigest()
    with engine.write_tx(app_env) as conn:
        cid = conn.execute('SELECT id FROM bank_consents WHERE member_id=?', (member,)).fetchone()[0]
        conn.execute("""INSERT INTO bank_link_sessions
            (id,browser_hash,member_id,token_ref,consent_id,state,expires_at)
            VALUES ('generated-session',?,?, 'private-sentinel',?,'pending',9999999999)""", (bound, member, cid))
    before = _snapshot(app_env)
    assert 'generated-session' in keyed.get('/connections').text
    result = _get(keyed, overview)
    assert result.get('pending_links') == [{'member_id': member, 'member_name': 'Generated Avery',
        'session_id': 'generated-session', 'connection_id': None, 'state': 'pending'}]
    assert 'pending_links' in workflow['operations'][workflow['start']]
    assert 'hosted_link_url' not in json.dumps(result) and bound not in json.dumps(result)
    assert 'generated-session' not in TestClient(keyed.app).get(overview).text
    assert _snapshot(app_env) == before
    saved = next(m for m in result['members'] if m['id'] == member)
    assert saved['consented'] and saved['latest_consent'] == {'id': cid, 'version': version, 'granted': True}
    assert keyed.post(consent, json=dict(body, granted=False)).status_code == 200
    withdrawn = next(m for m in _get(keyed, overview)['members'] if m['id'] == member)
    assert not withdrawn['consented'] and withdrawn['latest_consent']['id'] > cid
    assert withdrawn['latest_consent']['granted'] is False and withdrawn['latest_consent']['version'] == version
    key = str(uuid4())
    monkeypatch.setenv('API_TOKEN', key)
    get_settings.cache_clear()
    rotated = TestClient(keyed.app, headers={'Authorization': f'Bearer {key}'})
    assert _get(rotated, overview)['pending_links'] == []


@pytest.mark.parametrize('disconnect_first', [True, False])
def test_connection_withdrawal_is_not_provider_removal(keyed, app_env, monkeypatch, tmp_path, disconnect_first):
    workflow = keyed.get('/api/help').json()['workflows']['connections']
    overview = _path(workflow, workflow['start'])
    consent = _path(workflow, 'POST /connections/data/consent')
    disconnect = _path(workflow, 'POST /connections/data/disconnect')
    member_id = keyed.post(_path(workflow, 'POST /connections/data/member'),
                           json={'name': 'Generated Casey'}).raise_for_status().json()['member_id']
    version = _get(keyed, overview)['consent_version']
    grant = {'member_id': member_id, 'version': version, 'granted': True}
    keyed.post(consent, json=grant).raise_for_status()
    with engine.write_tx(app_env) as conn:
        connection_id = conn.execute("""INSERT INTO bank_connections(member_id,item_id,token_ref,consent_version,state)
            VALUES (?, 'generated', 'private-sentinel', ?, 'active')""", (member_id, version)).lastrowid
    assert 'Disconnect first' in TestClient(keyed.app).get('/connections').text
    instructions = workflow['operations']['POST ' + consent]
    assert instructions.index('disconnect first') < instructions.index('state=removed') < instructions.index('granted=false')
    assert 'leaves provider access' in instructions and 'blocks later disconnect' in instructions
    assert 'Never grant or re-grant' in instructions
    assert 'current consent' in workflow['operations']['POST ' + disconnect]

    # Exercise the member policy, removal transition and readback with no files or network.
    service = keyed.app.state.banking_service
    calls = []
    monkeypatch.setattr(service, '_post', lambda member, endpoint, payload, **kw: calls.append((member, endpoint)))
    monkeypatch.setattr(service, 'enabled', lambda: True)
    monkeypatch.setattr(service, 'strict_local', lambda: False)
    monkeypatch.setattr(service, 'credentials_file', tmp_path / 'unused')
    monkeypatch.setattr(service, 'private_dir', tmp_path)
    monkeypatch.setattr(service, '_store', SimpleNamespace(get=lambda _: 'generated', remove=lambda _: None))
    target = {'connection_id': connection_id}
    if disconnect_first:
        assert keyed.post(disconnect, json=target).json() == {'status': 'removed'}
        connection, = _get(keyed, overview)['connections']
        assert connection['id'] == connection_id and connection['state'] == 'removed'
        assert calls == [(member_id, '/item/remove')]
    keyed.post(consent, json=dict(grant, granted=False)).raise_for_status()
    if not disconnect_first:
        assert keyed.post(disconnect, json=target).json()['detail'] == 'current_member_consent_required'
        assert calls == []
    state = _get(keyed, overview)
    assert not next(m for m in state['members'] if m['id'] == member_id)['consented']
    assert state['connections'][0]['state'] == ('removed' if disconnect_first else 'active')


@pytest.mark.parametrize('total', [-1728, '1728', 1728.0])
def test_receipt_comparison_does_not_coerce_unsupported_totals(keyed, app_env, make_jpeg, fake_llm, total):
    from tests.test_receipt_decisions import _purchase, _stage

    tid = _purchase(app_env)
    detail = _stage(keyed, app_env, make_jpeg(), fake_llm)
    extraction = detail['extraction']['id']
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE ingest_extractions SET extracted_json=json_set(extracted_json,'$.total_cents',?) WHERE id=?",
                     (total, extraction))
    queue = _path(_feed(keyed), 'GET /api/bank-feed/late-receipts')
    before = _snapshot(app_env)
    assert not _get(keyed, queue)['rows']
    current = _get(keyed, f"/api/review/documents/{detail['doc_id']}")
    assert current['candidates'] is None
    assert 'Attach receipt evidence' not in TestClient(keyed.app).get('/review').text
    form = {'transaction_id': tid, 'reason': 'Generated', 'receipt_token': current['receipt_token']}
    assert keyed.post(f'/review/{extraction}/attach', data=form).status_code == 409
    assert _snapshot(app_env) == before


def test_connections_guide_and_local_binding_readback(keyed, app_env):
    workflow = keyed.get('/api/help').json()['workflows']['connections']
    assert workflow['start'] == 'GET /connections/data/overview'
    ops = workflow['operations']
    instructions = ops['POST /connections/data/bind']
    for name in ('provider_account_id', 'connection_id', 'expected_revision', 'included', 'ownership',
                 'owner_member_id', 'shared', 'personal', 'secondary', 'primary', 'new_name', 'new_kind'):
        assert name in instructions
    finish = ops['POST /connections/data/link/finish']
    assert 'same bearer' in finish and 'rotated' in finish and 'browser' in finish
    assert 'account holder' in workflow['handoff'] and 'session_id' in workflow['verify']
    assert 'No read recovers the private URL' in workflow['verify']
    overview = _path(workflow, workflow['start'])
    member_id = keyed.post(_path(workflow, 'POST /connections/data/member'),
                           json={'name': 'Generated Sam'}).json()['member_id']
    with engine.write_tx(app_env) as conn:
        connection = conn.execute("""INSERT INTO bank_connections(member_id,item_id,token_ref,consent_version,state)
            VALUES (?, 'generated', 'private-sentinel', 'generated', 'active')""", (member_id,)).lastrowid
        conn.execute("""INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
            VALUES (?, 'generated-id', 'Test', 'CAD', 'chequing')""", (connection,))
    snapshot = _get(keyed, overview)
    assert not snapshot['network_allowed'] and 'hosted_link_url' not in json.dumps(snapshot)
    member = next(m for m in snapshot['members'] if m['id'] == member_id)
    source, = snapshot['connections']
    provider, = source['accounts']
    assert provider['revision'] == 0
    body = {'connection_id': source['id'], 'provider_account_id': provider['provider_account_id'],
            'expected_revision': provider['revision'], 'included': True, 'ownership': 'personal',
            'owner_member_id': member['id'], 'role': 'primary', 'new_name': 'Test ledger', 'new_kind': 'chequing'}
    url = _path(workflow, 'POST /connections/data/bind')
    before = _snapshot(app_env)
    existing = next(a['id'] for a in snapshot['accounts'] if a['currency'] == provider['currency'])
    assert keyed.post(url, json=dict(body, account_id=existing)).status_code == 409
    assert keyed.post(url, json=dict(body, new_name='  ')).status_code == 409
    repeated = '{"included":false,' + json.dumps(body)[1:]
    assert keyed.post(url, content=repeated, headers={'Content-Type': 'application/json'}).status_code == 422
    assert _snapshot(app_env) == before
    assert keyed.post(url, json=body).status_code == 200
    state = _get(keyed, overview)
    bound, = state['connections'][0]['accounts']
    assert bound['revision'] == 1 and bound['owner_member_id'] == member_id and bound['included'] == 1
    assert bound['role'] == 'primary' and bound['ownership'] == 'personal'
    ledger = next(a for a in state['accounts'] if a['id'] == bound['account_id'])
    assert (ledger['name'], ledger['currency'], ledger['kind']) == ('Test ledger', 'CAD', 'chequing')
    saved = _snapshot(app_env)
    assert keyed.post(url, json=body).json()['detail'] == 'stale_binding'
    assert _snapshot(app_env) == saved


def test_empty_receipt_page_can_continue_to_match(keyed, app_env, make_jpeg, fake_llm):
    from app.db import repo_documents
    from app.ingest.schemas import ExtractedReceipt
    from tests.test_receipt_decisions import _purchase, _stage

    _purchase(app_env)
    foreign = ExtractedReceipt(merchant='Test', purchased_on='2031-05-05', total_cents=1728, currency='USD')
    with engine.write_tx(app_env) as conn:
        for n in range(200):
            doc = repo_documents.insert_source_document(conn, kind='receipt', original_name='generated.jpg',
                storage_ref=f'fixture-{n}.jpg', sha256=f'{n:064x}', mime_type='image/jpeg', status='needs_review')
            cursor = repo_documents.insert_extraction(conn, source_document_id=doc, doc_kind='receipt',
                extracted_json=foreign.model_dump_json(), confidence=.2, external_id=f'generated-{n}',
                proposed_account_id=None, proposed_category_id=None, review_status='pending')
    last = _stage(keyed, app_env, make_jpeg(), fake_llm)
    path = _path(_feed(keyed), 'GET /api/bank-feed/late-receipts')
    first = _get(keyed, path)
    assert first['rows'] == [] and first['next_after_extraction_id'] == cursor
    second = _get(keyed, path + f'?after_extraction_id={cursor}')
    match, = second['rows']
    assert second['next_after_extraction_id'] is None and match['doc_id'] == last['doc_id']
