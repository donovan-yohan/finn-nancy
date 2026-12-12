"""Generated Upload journeys. Hold real committed responses, not the database write."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from queue import Queue

import pytest
import uvicorn
from fastapi.responses import JSONResponse

from websockets.sync.client import connect

from tests.test_budget_phone_browser import _Tab, _browser


@pytest.fixture
def uploads(app_env):
    from app.web.app import create_app

    app = create_app()
    replies = Queue()
    gates = []

    @app.middleware('http')
    async def delay_ack(request, call_next):
        response = await call_next(request)
        if request.method != 'POST' or request.url.path != '/captures':
            return response
        assert response.status_code == 200
        body = json.loads(b''.join([chunk async for chunk in response.body_iterator]))
        release = threading.Event()
        gates.append(release)
        replies.put((body, release))
        assert await asyncio.to_thread(release.wait, 15)
        return JSONResponse(body)

    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan='off', access_log=False, log_config=None))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield f'http://127.0.0.1:{listener.getsockname()[1]}', replies
        finally:
            for gate in gates:
                gate.set()
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def _press(tab, selector, touch):
    x, y = tab.evaluate(f'''(() => {{
        const target = document.querySelector({json.dumps(selector)});
        const rect = target.getBoundingClientRect();
        const x = rect.x + rect.width/2, y = rect.y + rect.height/2;
        if (!target.contains(document.elementFromPoint(x,y))) throw Error('Target obscured');
        return [x,y];
    }})()''')
    if touch:
        tab.call('Input.dispatchTouchEvent', type='touchStart', touchPoints=[{'x': x, 'y': y}])
        tab.call('Input.dispatchTouchEvent', type='touchEnd', touchPoints=[])
    else:
        for event in ('mousePressed', 'mouseReleased'):
            tab.call('Input.dispatchMouseEvent', type=event, x=x, y=y, button='left', clickCount=1)


def _disable_sync(tab):
    tab.call('Page.addScriptToEvaluateOnNewDocument', source='''
        delete ServiceWorkerRegistration.prototype.sync;
    ''')


def _submit(tab, origin, paths, touch, worker, peer=False):
    tab.call('Page.enable')
    tab.call('Emulation.setDeviceMetricsOverride', width=390 if touch else 1440,
             height=844 if touch else 1000, mobile=touch, deviceScaleFactor=1)
    tab.call('Emulation.setTouchEmulationEnabled', enabled=touch)
    # Give one sender the lease deterministically. The installed worker, storage,
    # HTTP requests and notifications all run in Chromium, not in a mock outbox.
    if worker or peer:
        tab.call('Page.addScriptToEvaluateOnNewDocument', source='''
            Object.defineProperty(window, 'FinnCaptureStore', {set(store) {
                Object.defineProperty(window, 'FinnCaptureStore', {value: {
                    ...store, claimDueCapture: async () => null
                }});
            }, configurable: true});
        ''')
    if not worker:
        _disable_sync(tab)
    tab.call('Page.navigate', url=origin + '/')
    tab.until('!!navigator.serviceWorker?.controller && document.readyState === "complete"')
    _press(tab, 'nav a[href="/upload"]', touch)
    tab.until('!!document.querySelector("[data-capture-picker][data-show-when-bound]:not([hidden])")')
    tab.evaluate('''window.workerUpdates = 0;
        navigator.serviceWorker.addEventListener('message', event => {
            if (event.isTrusted && event.data.type === 'capture-outbox-updated') workerUpdates++;
        });
        window.pagePosts = 0;
        const send = window.fetch;
        window.fetch = (url, options) => {
            if (url === '/captures') pagePosts++;
            return send(url, options);
        };''')
    root = tab.call('DOM.getDocument')['root']['nodeId']
    field = tab.call('DOM.querySelector', nodeId=root, selector='#capture-page-files')['nodeId']
    tab.call('DOM.setFileInputFiles', nodeId=field, files=[str(path) for path in paths])
    _press(tab, '[data-capture-form] button[type=submit]', touch)
    tab.until('document.querySelector(".capture-toast-link")?.innerText.includes("queued")')


@pytest.mark.parametrize('touch', [False, True])
def test_worker_ack_replaces_pending_on_upload(uploads, tmp_path, make_jpeg, touch):
    origin, replies = uploads
    file = tmp_path / 'Generated.jpg'
    file.write_bytes(make_jpeg())
    with _browser(tmp_path) as tab:
        _submit(tab, origin, [file], touch, worker=True)
        ack, release = replies.get(timeout=8)
        ident = ack['client_capture_id']
        tab.until('document.querySelector("#capture-announcer").textContent.includes("Pending")')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{ident}").then(r => r.file.size)') == file.stat().st_size
        assert 'Saved' not in tab.evaluate('document.querySelector("#toast").innerText')
        assert 'Queued on this device' in tab.evaluate('document.querySelector("#results").innerText')
        assert tab.evaluate('document.querySelector("#capture-announcer[role=status][aria-live=polite]") !== null')
        tab.sample(f'upload-{touch}-pending')
        release.set()
        tab.until('workerUpdates > 0')
        assert tab.evaluate('pagePosts') == 0
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{ident}").then(r => r.file === null)')
        tab.until('document.querySelector("#capture-announcer").textContent.includes("Saved on server")')
        assert 'Generated.jpg' in tab.evaluate('document.querySelector("#capture-announcer").textContent')
        row = f'#results [data-capture-id="{ident}"]'
        assert 'Saved on server' in tab.evaluate(f'document.querySelector(\'{row}\').innerText')
        assert 'Saved on server' in tab.evaluate('document.querySelector("#toast").innerText')
        assert tab.evaluate('document.querySelector(".capture-toast-link").href === document.querySelector("#results a").href')
        tab.sample(f'upload-{touch}-ack')
        _press(tab, row, touch)
        tab.until('location.hash === "#returned-file" && !!document.querySelector("#returned-file")')
        assert tab.evaluate('document.querySelector("#returned-file").dataset.serverDocumentId') == str(ack['source_document_id'])


def test_foreground_peer_ack_updates_originating_upload_without_sync(uploads, tmp_path, make_jpeg):
    origin, replies = uploads
    file = tmp_path / 'Origin.jpg'
    file.write_bytes(make_jpeg())
    with _browser(tmp_path) as tab:
        _submit(tab, origin, [file], touch=False, worker=False, peer=True)
        tab.until('document.querySelector("#capture-announcer").textContent.includes("Pending")')
        ident = tab.evaluate('document.querySelector("#results a").dataset.captureId')
        assert tab.evaluate('navigator.serviceWorker.ready.then(r => !r.sync)')
        target = tab.call('Target.createTarget', url='about:blank', background=True)['targetId']
        port = tab.socket.remote_address[1]
        with connect(f'ws://127.0.0.1:{port}/devtools/page/{target}', proxy=None, open_timeout=5) as socket:
            peer = _Tab(socket)
            peer.call('Page.enable')
            _disable_sync(peer)
            peer.call('Page.addScriptToEvaluateOnNewDocument', source='''
                window.posted = [];
                const send = window.fetch;
                window.fetch = (url, options) => {
                    if (url === '/captures') posted.push(options.body.get('client_capture_id'));
                    return send(url, options);
                };
            ''')
            peer.call('Page.navigate', url=origin + '/upload')
            ack, release = replies.get(timeout=8)
            assert ack['client_capture_id'] == ident and not ack['replayed']
            assert peer.evaluate('posted') == [ident]
            assert peer.evaluate('navigator.serviceWorker.ready.then(r => !r.sync)')
            assert tab.evaluate('document.visibilityState') == 'visible'
            assert 'Pending' in tab.evaluate('document.querySelector("#results").innerText')
            release.set()
            tab.until(f'FinnCaptureStore.getCapture("{ident}").then(r => r.file === null)')
            tab.until('document.querySelector("#capture-announcer").textContent.includes("Origin.jpg: Saved on server")')
            assert 'Origin.jpg: Saved on server' in tab.evaluate('document.querySelector("#results").innerText')
            assert 'Saved on server' in tab.evaluate('document.querySelector("#toast").innerText')
            expected = f'/processing?file_id={ack["source_document_id"]}&capture_id={ident}#returned-file'
            assert tab.evaluate('document.querySelector("#results a").getAttribute("href")') == expected
            assert tab.evaluate('[pagePosts, workerUpdates]') == [0, 0]
            assert peer.evaluate('document.querySelector("#results").innerText') == ''
            assert replies.empty()
            tab.sample('upload-peer-ack')


@pytest.mark.parametrize('worker', [False, True])
@pytest.mark.parametrize('fault', ['wrong-id', 'no-durable', 'wrong-durable', 'removed', None])
def test_partial_ack_matches_capture_not_document(uploads, tmp_path, make_jpeg, worker, fault):
    touch = fault != 'wrong-id'
    origin, replies = uploads
    paths = [tmp_path / 'First.jpg', tmp_path / 'Second.jpg']
    raw = make_jpeg()
    for path in paths:
        path.write_bytes(raw)
    with _browser(tmp_path) as tab:
        _submit(tab, origin, paths, touch, worker=worker)
        first, release_first = replies.get(timeout=8)
        release_first.set()
        second, release_second = replies.get(timeout=8)
        assert tab.evaluate('pagePosts') == (0 if worker else 2)
        if worker:
            tab.until('workerUpdates > 0')
        assert first['source_document_id'] == second['source_document_id']
        saved, held = first['client_capture_id'], second['client_capture_id']
        assert held != saved
        held_row = f'#results [data-capture-id="{held}"]'
        saved_row = f'#results [data-capture-id="{saved}"]'
        held_name, saved_name = [tab.evaluate(f'FinnCaptureStore.getCapture("{key}").then(r => r.name)')
                                 for key in (held, saved)]
        tab.until('document.querySelector("#capture-announcer").textContent.includes("Saved on server")')
        assert saved_name in tab.evaluate('document.querySelector("#capture-announcer").textContent')
        assert held_name not in tab.evaluate('document.querySelector("#capture-announcer").textContent')
        assert '1 of 2 saved on server' in tab.evaluate('document.querySelector("#toast").innerText')
        assert f'{saved_name}: Saved on server' in tab.evaluate(f'document.querySelector(\'{saved_row}\').innerText')
        assert f'{held_name}: Pending' in tab.evaluate(f'document.querySelector(\'{held_row}\').innerText')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{held}").then(r => r.file.size)') == len(raw)
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{saved}").then(r => r.file === null)')
        tab.sample(f'upload-worker-{worker}-{fault}-partial')
        if fault == 'wrong-id':
            second['client_capture_id'] = saved
        elif fault == 'no-durable':
            second.pop('durable')
        elif fault == 'wrong-durable':
            second['durable'] = 'true'
        elif fault == 'removed':
            second.update(source_document_id=None, server_state='failed')
        release_second.set()
        if not fault:
            tab.until('document.querySelector("#toast").innerText.includes("2 of 2 saved on server")')
            assert 'Pending' not in tab.evaluate('document.querySelector("#results").innerText')
            return
        tab.until('document.querySelector("#capture-announcer").textContent.includes("Retry in Processing")')
        assert held_name in tab.evaluate('document.querySelector("#capture-announcer").textContent')
        assert 'Saved' not in tab.evaluate(f'document.querySelector(\'{held_row}\').innerText')
        assert '1 of 2 saved on server' in tab.evaluate('document.querySelector("#toast").innerText')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{held}").then(r => r.file.size)') == len(raw)
        _press(tab, held_row, touch)
        retry = f'#capture-status-list [data-capture-id="{held}"] button'
        tab.until(f'!!document.querySelector(\'{retry}\')')
        _press(tab, retry, touch)
        replay, release = replies.get(timeout=8)
        assert replay['replayed'] and replay['client_capture_id'] == held
        release.set()
        tab.until(f'FinnCaptureStore.getCapture("{held}").then(r => r.file === null)')
        assert replies.empty()
