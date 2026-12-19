"""Composed household banking journey with generated provider fixtures only."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import time

import pytest

from tests.test_banking_feed import banking  # noqa: F401 - fixture reuse
from tests.test_budget_phone_browser import _browser
from tests.test_goal_preview_browser import _server
from tests.test_review_api import _get, keyed  # noqa: F401 - fixture reuse


ROOT = Path(__file__).resolve().parents[1]


def test_banking_cdp_teardown_contract():
    if not shutil.which('node'):
        pytest.skip('Node required for banking CDP harness checks')
    result = subprocess.run(['node', '--test', 'tests/js/banking_cdp.test.cjs', 'tests/js/banking_pointer.test.cjs'],
        cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_two_member_banking_browser_journey():
    if not shutil.which('node'):
        pytest.skip('Node required for generated banking browser acceptance')
    chrome = Path(os.environ.get('CHROMIUM_BIN', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'))
    if not chrome.exists():
        pytest.skip('Chromium required for generated banking browser acceptance')
    result = subprocess.run(
        ['node', 'tests/browser/banking.cjs'], cwd=ROOT,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout.splitlines()[-1])
    assert receipt['passed'] == len(receipt['cases']) == 16
    assert any('Plaid facts, missing evidence, no preselection' in case for case in receipt['cases'])
    for scenario in ('Link redraw', 'A hourly, B manual', 'lost receipt', 'server off',
                     'isolated cards', 'failed sync retains success time', 'new browser cannot edit'):
        assert any(scenario in case for case in receipt['cases']), scenario
    artifacts = Path(receipt['artifacts'])
    captures = json.loads((artifacts / 'schedule-evidence.json').read_text())
    expected = {f'schedule-{mode}-{width}-{theme}'
                for mode in ('hourly', 'manual', 'disabled', 'server-off', 'failed', 'enlarged')
                for width in ((320, 390) if mode == 'enlarged' else (320, 390, 768, 1440))
                for theme in ('light', 'dark')}
    expected.update(('schedule-repair-320-light', 'schedule-consent-390-dark', 'schedule-unauthorized-390-light'))
    assert {capture['name'] for capture in captures} == expected
    for name in expected | {'schedule-link-1', 'schedule-link-2', 'schedule-before-mapping', 'schedule-read-failed'}:
        assert (artifacts / f'{name}.png').stat().st_size > 0


def _held(tab, method, url):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        for event in tab.events:
            if event['method'] == 'Fetch.requestPaused':
                tab.events.remove(event)
                paused = event['params']
                assert paused['request']['method'] == method and paused['request']['url'] == url
                return paused
        tab.events.append(json.loads(tab.socket.recv(timeout=max(0, deadline - time.monotonic()))))
    pytest.fail(f'No held {method} {url}')


def _open(tab, origin, route, endpoint):
    tab.call('Emulation.setDeviceMetricsOverride', width=1000, height=1050, mobile=False, deviceScaleFactor=1)
    tab.call('Runtime.enable')
    tab.call('Network.enable')
    tab.call('Network.setBypassServiceWorker', bypass=True)
    tab.call('Page.navigate', url=origin + route)
    tab.until("""document.readyState === 'complete' && !!document.querySelector('[data-banking-ready=true]') &&
                 !document.getAnimations().some(a => a.id === 'fn-presence')""")
    tab.call('Fetch.enable', patterns=[{'urlPattern': origin + endpoint}, {'resourceType': 'Document'}])


def _submit(tab, origin, endpoint, button):
    tab.evaluate("window.beforeReload = true")
    tab.click(button)
    post = _held(tab, 'POST', origin + endpoint)
    assert tab.evaluate(button + ".matches(':disabled[aria-busy=true][data-fn-motion=pending]')")
    assert not tab.evaluate("!!document.querySelector('[data-banking] :is(input,select,textarea):disabled')")
    body = json.loads(post['request']['postData'])
    assert body['reason'] == 'Generated review'
    return post['requestId'], body


def _finish_requests(tab, expected_statuses):
    tab.call('Fetch.disable')
    assert not any(event['method'] == 'Fetch.requestPaused' for event in tab.events)
    writes = [e['params']['requestId'] for e in tab.events
              if e['method'] == 'Network.requestWillBeSent' and e['params']['request']['method'] == 'POST']
    for write, status in zip(writes, expected_statuses, strict=True):
        assert [e['params']['response']['status'] for e in tab.events
                if e['method'] == 'Network.responseReceived' and e['params']['requestId'] == write] == [status]


def _feed(tab, origin, post, button, case, *, switch_to=None):
    # Read the outgoing form in its own navigation turn. CDP evaluation
    # during a held document request can wait for the successor instead.
    tab.call('Runtime.addBinding', name='leavingForm')
    tab.evaluate(f"""navigation.addEventListener('navigate', () => queueMicrotask(() => {{
        const button = {button};
        const before = button.dataset.fnMotion;
        const next = {json.dumps(switch_to)} && document.querySelector('[value="match:{switch_to}"]');
        next?.click();
        const alertCleared = !!document.querySelector('#banking-error[hidden]:empty');
        leavingForm(JSON.stringify([before, button.dataset.fnMotion, next?.checked,
                                    button.disabled, button.hasAttribute('aria-busy'), alertCleared]));
    }}), {{once:true}})""")
    tab.call('Fetch.continueRequest', requestId=post)
    feed = _held(tab, 'GET', origin + '/bank-feed')
    tab.sample(f'banking-{case}-response')
    tab.call('Fetch.continueRequest', requestId=feed['requestId'])
    tab.until("""!window.beforeReload && location.pathname === '/bank-feed' && document.readyState === 'complete'
                 && !!document.querySelector('[data-banking=feed][data-banking-ready=true] h1')""")
    heading = tab.evaluate("document.querySelector('[data-banking] h1').dataset.fnMotion")
    _finish_requests(tab, [409, 200] if case == 'refused' else [200])
    state, = [json.loads(e['params']['payload']) for e in tab.events if e['method'] == 'Runtime.bindingCalled']
    expected = 'accepted' if case in ('unchanged', 'refused') else None
    assert state == ['accepted' if switch_to else expected, expected, True if switch_to else None, False, False, True]
    assert heading == expected


@pytest.mark.parametrize('edit', ['unchanged', 'exclude', 'after-confirmation', 'refused'])
def test_decision_confirmation(banking, app_env, tmp_path, monkeypatch, edit):
    from app.config import Settings, get_settings
    from app.web.app import create_app
    from tests.test_receipt_decisions import _purchase

    service, connection, *_ = banking
    service.sync(connection)
    subject = service.feed()[0]['id']
    first, second = [_purchase(service.db_path, cents=1234, day='2026-06-12', ref=ref) for ref in ('A', 'B')]
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DB_PATH', str(service.db_path))
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    app = create_app()
    monkeypatch.setattr('app.web.app.create_app', lambda: app)
    with _server() as origin, _browser(tmp_path) as tab:
        app.state.banking_service.origin = origin
        endpoint = f'/connections/data/decision/{subject}'
        _open(tab, origin, f'/bank-feed/{subject}', endpoint)
        button = "document.querySelector('#banking-decision button')"
        selection = 'new' if edit == 'refused' else f'match:{first}'
        tab.click(f"""document.querySelector('[name=action][value="{selection}"]')""")
        tab.click("document.querySelector('#banking-reason')")
        tab.call('Input.insertText', text='Generated review')
        post, body = _submit(tab, origin, endpoint, button)
        if edit == 'refused':
            assert body['action'] == 'new' and not body['acknowledge_candidates']
            tab.call('Fetch.continueRequest', requestId=post)
            tab.until("document.querySelector('#banking-error:not([hidden])')?.innerText.includes('equal-amount')")
            assert tab.evaluate(button + ".matches(':enabled:not([data-fn-motion]):not([aria-busy])')")
            assert service.review_plan(subject)['association'] is None
            tab.click(f"""document.querySelector('[name=action][value="match:{first}"]')""")
            assert tab.evaluate("document.querySelector('#banking-error').checkVisibility()")
            post, body = _submit(tab, origin, endpoint, button)
            assert tab.evaluate("document.querySelector('#banking-error[hidden]:empty') !== null")
        assert body['action'] == 'match' and body['transaction_id'] == first
        if edit == 'exclude':
            tab.click("document.querySelector('[value=exclude]')")
            assert tab.evaluate("document.querySelector('[name=action]:checked').value") == 'exclude'
        _feed(tab, origin, post, button, edit, switch_to=second if edit == 'after-confirmation' else None)
        assert service.review_plan(subject)['association']['transaction_id'] == first
        assert tab.evaluate(f"""document.querySelector('a[href="/txn/{first}/edit"]') !== null""")


@pytest.mark.parametrize('kind', ['receipt', 'alert'])
def test_feed_confirmation_edits(keyed, app_env, make_jpeg, fake_llm, tmp_path, monkeypatch, kind):
    from tests.test_feed_review_api import _seed_alerts
    from tests.test_receipt_decisions import _purchase, _stage

    if kind == 'receipt':
        first = _purchase(app_env)
        second = _purchase(app_env, ref='generated:other')
        detail = _stage(keyed, app_env, make_jpeg(), fake_llm)
        endpoint = '/connections/data/receipt'
        button = "document.querySelector('.banking-receipt button')"
    else:
        _seed_alerts(keyed, app_env, monkeypatch)
        alert, = _get(keyed, '/api/bank-feed/alerts')['rows']
        endpoint = f"/connections/data/rogers-alert/{alert['id']}"
        button = "document.querySelector('.banking-alert [value=dismiss]')"
    monkeypatch.setattr('app.web.app.create_app', lambda: keyed.app)
    with _server() as origin, _browser(tmp_path) as tab:
        keyed.app.state.banking_service.origin = origin
        _open(tab, origin, '/bank-feed', endpoint)
        if kind == 'receipt':
            tab.evaluate(f"document.querySelector('.banking-receipt select').value = '{first}'")
        else:
            tab.click("document.querySelector('[data-rogers-alert] > summary')")
            # Disclosure motion starts on the frame after native activation.
            tab.evaluate('new Promise(requestAnimationFrame)')
            tab.until("!document.getAnimations().some(a => a.id === 'fn-presence')")
        reason = f"document.querySelector('.banking-{kind} textarea')"
        tab.click(reason)
        tab.call('Input.insertText', text='Generated review')
        post, body = _submit(tab, origin, endpoint, button)
        if kind == 'receipt':
            assert body['transaction_id'] == first
            tab.evaluate(f"document.querySelector('.banking-receipt select').value = '{second}'")
        else:
            assert body['action'] == 'dismiss' and body['account_id'] is None
            tab.evaluate(reason + '.focus()')
            tab.call('Input.insertText', text='Edited')
            assert 'Edited' in tab.evaluate(reason + '.value')
        _feed(tab, origin, post, button, kind)
    if kind == 'receipt':
        record = _get(keyed, f"/api/review/documents/{detail['doc_id']}")
        assert record['attachment'] == {'transaction_id': first, 'reason': 'Generated review'}
    else:
        record = _get(keyed, alert['detail_href'])
        assert record['decision'] == 'dismiss' and record['reason'] == 'Generated review'
