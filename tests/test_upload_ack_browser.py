"""Generated Upload journeys. Hold real committed responses, not the database write."""
from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
from queue import Queue

import httpx
import pytest
import uvicorn
from fastapi.responses import JSONResponse, Response

from websockets.sync.client import connect

from tests.test_budget_phone_browser import _Tab, _browser


@pytest.fixture
def legacy_assets():
    return {}


@pytest.fixture
def uploads(app_env, legacy_assets):
    from app.web.app import create_app

    app = create_app()
    replies = Queue()
    gates = []

    @app.middleware('http')
    async def delay_ack(request, call_next):
        if request.url.path in legacy_assets and not request.url.query:
            return Response(legacy_assets[request.url.path], media_type='application/javascript',
                            headers={'Cache-Control': 'no-store'})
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
    # A row's text can update while the opening results region still clips it.
    x, y = tab.evaluate(f'''(async () => {{
        const selector = {json.dumps(selector)}, target = document.querySelector(selector);
        const deadline = performance.now() + 2000;
        let previous;
        while (performance.now() < deadline) {{
            await new Promise(requestAnimationFrame);
            if (!target || target !== document.querySelector(selector)) throw Error('Target replaced');
            const rect = target.getBoundingClientRect();
            const x = rect.x + rect.width/2, y = rect.y + rect.height/2;
            const ready = !target.matches(':disabled') && rect.width && rect.height &&
                target.contains(document.elementFromPoint(x,y));
            if (ready && previous?.x === x && previous.y === y &&
                previous.width === rect.width && previous.height === rect.height) return [x,y];
            previous = ready ? {{x, y, width:rect.width, height:rect.height}} : null;
        }}
        throw Error('Target obscured or moving');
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
                    ...store, claimDueCapture: async () => null,
                    async putCapture(record) {
                        if (window.holdStorage) await new Promise(resolve => { window.releaseStorage = resolve });
                        return store.putCapture(record);
                    }
                }});
            }, configurable: true});
        ''')
    if peer:
        # Pause before the real IndexedDB commit, separately from the HTTP ACK.
        tab.call('Page.addScriptToEvaluateOnNewDocument', source='''
            window.holdStorage = true;
            window.boxes = () => [...document.querySelectorAll('[data-capture-form] :is(input, button, p)')]
              .map(el => {const {x,y,width,height} = el.getBoundingClientRect(); return [x,y,width,height]});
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
    if peer:
        before = tab.evaluate('boxes()')
    _press(tab, '[data-capture-form] button[type=submit]', touch)
    if peer:
        tab.until('!!window.releaseStorage')
        assert tab.evaluate('boxes()') == before
        assert tab.evaluate('document.querySelector("main button[aria-busy=true]")?.innerText') == 'Upload'
        assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted], #results a")')
        tab.sample('upload-storing')
        tab.evaluate('releaseStorage()')
    tab.until('document.querySelector(".capture-toast-link")?.innerText.includes("queued")')


def test_share_fallback_reload_only_restores_matching_ack(uploads, tmp_path, make_jpeg):
    origin, replies = uploads
    files = [('files', (f'{i}.jpg', make_jpeg(color=(i, 0, 0)), 'image/jpeg')) for i in (0, 80, 160)]
    with httpx.Client(base_url=origin, trust_env=False) as client:
        redirect = client.post('/share-target', files=files)
        assert redirect.status_code == 303
        assert redirect.next_request is not None
        location = redirect.next_request.url
        held, conflict, saved = location.params.get_list('capture_id')
        doc = client.get(f'/captures/{saved}').json()['source_document_id']
        assert client.get(f'/captures/{conflict}').json()['source_document_id'] != doc

    with _browser(tmp_path) as tab:
        tab.call('Page.navigate', url=str(location))
        tab.until('document.querySelectorAll("#results a").length === 3 && !!navigator.serviceWorker.controller')
        # Let the initial processing poll finish before changing device custody.
        tab.until('FinnCaptureStore.listCaptures().then(rows => rows.every(r => r.updatedAt !== r.createdAt))')
        # Simulate a device still awaiting its POST reply and an unrelated document ACK.
        tab.evaluate(f'''(async () => {{
            const store = FinnCaptureStore;
            const file = new File(['device original'], 'held.jpg');
            await store.putCapture(store.createCaptureRecord(file, {{}}, () => "{held}"));
            await store.claimDueCapture(Date.now());
            await store.updateCapture("{conflict}", r => ({{...r, serverDocumentId: {doc}}}));
            await store.updateCapture("{saved}", r => ({{...r, serverState: null}}));
        }})()''')
        tab.call('Page.reload')
        tab.until('performance.getEntriesByType("navigation")[0].type === "reload" && '
                  'document.querySelector("#processing-nav-count")?.textContent === "3"')
        assert tab.evaluate('[...document.querySelectorAll("#results a")].map(a => a.dataset.captureId)') == [saved]
        assert 'Saved on server' in tab.evaluate('document.querySelector("#results").innerText')
        assert 'Shared files saved' in tab.evaluate('document.querySelector("#toast").innerText')
        assert tab.evaluate('document.querySelector("#results a").getAttribute("href")') == (
            f'/processing?file_id={doc}&capture_id={saved}#returned-file')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{held}").then(r => r.file.text())') == 'device original'
        # A processing poll must not rebind a conflicting ACK for the next reload.
        tab.until(f'FinnCaptureStore.getCapture("{saved}").then(r => !!r.serverState)')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{conflict}").then(r => r.serverDocumentId)') == doc
        assert replies.empty()


def test_share_reload_retires_only_confirmed_removal(uploads, tmp_path, make_jpeg):
    origin, replies = uploads
    files = [('files', ('same.jpg', make_jpeg(color=(i, 0, 0)), 'image/jpeg')) for i in (0, 160)]
    with httpx.Client(base_url=origin, trust_env=False) as client, _browser(tmp_path) as tab:
        redirect = client.post('/share-target', files=files)
        assert redirect.status_code == 303
        assert redirect.next_request is not None
        location = redirect.next_request.url
        removed, kept = location.params.get_list('capture_id')
        doc, neighbor = [client.get(f'/captures/{key}').json()['source_document_id'] for key in (removed, kept)]
        assert doc != neighbor
        tab.call('Emulation.setDeviceMetricsOverride', width=1440, height=1000, mobile=False, deviceScaleFactor=1)
        tab.call('Page.navigate', url=str(location))
        tab.until('document.querySelectorAll("#results a").length === 2 && !!navigator.serviceWorker.controller')
        tab.call('Page.reload')
        tab.until('performance.getEntriesByType("navigation")[0].type === "reload" && '
                  'document.querySelectorAll("#results a").length === 2')
        tab.evaluate("""window.row = id => document.querySelector(`#results [data-capture-id="${id}"]`);
            document.querySelector('.capture-toast-link').focus()""")
        for key, file_id in ((removed, doc), (kept, neighbor)):
            assert tab.evaluate(f'row("{key}").getAttribute("href")') == (
                f'/processing?file_id={file_id}&capture_id={key}#returned-file')
            assert 'Saved on server' in tab.evaluate(f'row("{key}").innerText')

        # The neighbor's failed lookup is not evidence of removal.
        tab.call('Network.enable')
        tab.call('Network.setBlockedURLs', urls=[f'{origin}/captures/{kept}'])
        _offline(tab, True)
        assert client.post(f'/review/doc/{doc}/delete').status_code == 303
        status = client.get(f'/captures/{removed}').raise_for_status().json()
        assert status['client_capture_id'] == removed and status['durable'] is True
        assert status['source_document_id'] is None and status['server_state'] == 'failed'
        _offline(tab, False)
        tab.until(f'FinnCaptureStore.getCapture("{removed}").then(r => '
                  'r.serverDocumentId === null && r.serverState === "failed" && r.file === null && !!r.durableAt)')
        tab.until('document.querySelector("#capture-announcer").textContent.includes("File no longer available")')
        assert any(e['method'] == 'Network.loadingFailed' and e['params'].get('blockedReason') == 'inspector'
                   for e in tab.events)
        assert 'File no longer available' in tab.evaluate(f'row("{removed}").innerText')
        assert not tab.evaluate(f'row("{removed}").hasAttribute("data-fn-motion")')
        assert tab.evaluate(f'row("{removed}").getAttribute("href")') == '/processing'
        assert '1 of 2 saved on server' in tab.evaluate('document.querySelector("#toast").innerText')
        assert 'Saved on server' in tab.evaluate(f'row("{kept}").innerText')
        assert tab.evaluate(f'row("{kept}").getAttribute("href")') == (
            f'/processing?file_id={neighbor}&capture_id={kept}#returned-file')
        tab.sample('share-removed-after-reload')
        tab.call('Network.setBlockedURLs', urls=[])
        _press(tab, f'#results [data-capture-id="{kept}"]', False)
        tab.until('location.hash === "#returned-file" && '
                  'document.querySelector("#processing-nav-count")?.textContent === "1"')
        assert tab.evaluate('document.querySelector("#returned-file").dataset.serverDocumentId') == str(neighbor)
        assert tab.evaluate('document.querySelector("#capture-center").hidden')
        assert replies.empty()


def test_upload_toast_retires_only_confirmed_removal(uploads, tmp_path, make_jpeg):
    origin, replies = uploads
    file = tmp_path / 'Generated.jpg'
    file.write_bytes(make_jpeg())
    with _browser(tmp_path) as tab:
        _submit(tab, origin, [file], touch=False, worker=False)
        ack, release = replies.get(timeout=8)
        ident, doc = ack['client_capture_id'], ack['source_document_id']
        release.set()
        tab.until('document.querySelector(".capture-toast-link")?.innerText.includes("Saved on server")')
        tab.evaluate('window.notice = document.querySelector(".capture-toast-link"); notice.focus()')
        assert tab.evaluate('notice.getAttribute("href")') == (
            f'/processing?file_id={doc}&capture_id={ident}#returned-file')
        with httpx.Client(base_url=origin, trust_env=False) as client:
            assert client.post(f'/review/doc/{doc}/delete').status_code == 303
        tab.until(f'FinnCaptureStore.getCapture("{ident}").then(r => r.serverDocumentId === null && !r.file)')
        tab.until('notice.innerText.includes("File no longer available")')
        for link in ('notice', 'document.querySelector("#results a")'):
            assert tab.evaluate(f'{link}.getAttribute("href")') == '/processing'
            assert not re.search('saved|retry|pending|device', tab.evaluate(f'{link}.innerText'), re.I)
        assert tab.evaluate('pagePosts') == 1 and replies.empty()


def _saved_upload(tab, uploads, tmp_path, make_jpeg):
    origin, replies = uploads
    file = tmp_path / 'Generated.jpg'
    file.write_bytes(make_jpeg())
    # Allow tests to pause the outbox at transaction boundaries, keeping the real store.
    tab.call('Page.addScriptToEvaluateOnNewDocument', source="""
        Object.defineProperty(window, 'FinnCaptureStore', {configurable: true, set(store) {
            Object.defineProperty(window, 'FinnCaptureStore', {value: {...store}});
        }});
    """)
    _submit(tab, origin, [file], touch=False, worker=False)
    ack, release = replies.get(timeout=8)
    release.set()
    tab.evaluate(f'window.captureId = "{ack["client_capture_id"]}"')
    tab.evaluate("""
        window.readAck = () => FinnCaptureStore.getCapture(captureId);
        window.poll = () => document.dispatchEvent(new Event('visibilitychange'));
        window.reads = [];
        const sendStatus = window.fetch;
        window.fetch = async (...args) => {
            const response = await sendStatus(...args);
            if (args[0] === '/captures/' + captureId) {
                const s = await response.clone().json();
                reads.push([s.server_state, s.source_document_id]);
            }
            return response;
        };
    """)
    tab.until('readAck().then(r => r.onlineAckTelemetryRecorded && !r.file)')
    tab.until('document.querySelector(".capture-toast-link")?.innerText.includes("Saved on server")')
    tab.evaluate('document.querySelector(".capture-toast-link").focus()')
    return ack['source_document_id']


def _assert_removed_upload(tab, replies):
    assert tab.evaluate('readAck().then(r => [r.serverDocumentId, r.serverState, r.file, !!r.durableAt])') == [
        None, 'failed', None, True]
    tab.until('document.querySelector("#capture-announcer").textContent.includes("File no longer available")')
    for selector in ('.capture-toast-link', '#results a'):
        link = f'document.querySelector("{selector}")'
        assert tab.evaluate(f'{link}.getAttribute("href")') == '/processing'
        assert tab.evaluate(f'{link}.innerText').endswith('File no longer available · View processing')
    assert tab.evaluate('pagePosts') == 1 and replies.empty()


def test_confirmed_removal_races_processing_failure(uploads, app_env, tmp_path, make_jpeg):
    from app.db import engine

    origin, replies = uploads
    with httpx.Client(base_url=origin, trust_env=False) as client, _browser(tmp_path) as tab:
        doc = _saved_upload(tab, uploads, tmp_path, make_jpeg)
        # Each poll has consumed its real GET but not started its IndexedDB write.
        tab.evaluate("""
            window.writes = [];
            const update = FinnCaptureStore.updateCapture;
            FinnCaptureStore.updateCapture = async (...args) => {
                const gate = {};
                writes.push(gate);
                await new Promise(resolve => { gate.release = resolve });
                try { return await update(...args); } finally { gate.done = true; }
            };
        """)
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE source_documents SET status='needs_review' WHERE id=?", (doc,))
        tab.evaluate('poll()')
        tab.until('writes.length === 1')
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE jobs SET status='dead' WHERE source_document_id=?", (doc,))
        tab.evaluate('poll()')
        tab.until('writes.length === 2')
        assert client.post(f'/review/doc/{doc}/delete').status_code == 303
        tab.evaluate('poll()')
        tab.until('writes.length === 3')
        assert tab.evaluate('reads') == [['needs_review', doc], ['failed', doc], ['failed', None]]
        assert tab.evaluate('readAck().then(r => r.state)') == 'saved'
        tab.evaluate('writes[1].release()')
        tab.until('writes[1].done')
        assert tab.evaluate('readAck().then(r => [r.state, r.serverDocumentId])') == ['failed', doc]
        tab.evaluate('writes[2].release()')
        tab.until('writes[2].done')
        _assert_removed_upload(tab, replies)
        # A late review response must neither restore the link nor announce success.
        tab.evaluate('writes[0].release()')
        tab.until('writes[0].done')
        assert 'File no longer available' in tab.evaluate('document.querySelector("#capture-announcer").textContent')
        _assert_removed_upload(tab, replies)


def test_confirmed_removal_recovers_failed_ack_on_reconnect(uploads, app_env, tmp_path, make_jpeg):
    from app.db import engine

    origin, replies = uploads
    with httpx.Client(base_url=origin, trust_env=False) as client, _browser(tmp_path) as tab:
        doc = _saved_upload(tab, uploads, tmp_path, make_jpeg)
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE jobs SET status='dead' WHERE source_document_id=?", (doc,))
        tab.evaluate('poll()')
        tab.until('readAck().then(r => r.state === "failed")')
        # A failed ACK gets a recovery read, not a recurring timer.
        tab.evaluate('new Promise(resolve => setTimeout(resolve, 2200))')
        assert tab.evaluate('reads') == [['failed', doc]]
        tab.call('Network.enable')
        _offline(tab, True)
        assert client.post(f'/review/doc/{doc}/delete').status_code == 303
        _offline(tab, False)
        tab.until('document.querySelector("#capture-announcer").textContent.includes("Back online") || reads.length > 1')
        tab.evaluate('new Promise(resolve => setTimeout(resolve, 2200))')
        assert tab.evaluate('reads') == [['failed', doc], ['failed', None]]
        _assert_removed_upload(tab, replies)


@pytest.mark.parametrize('replacement', ['other-ack', 'device'])
def test_confirmed_removal_cannot_retire_replacement(uploads, tmp_path, make_jpeg, replacement):
    origin, replies = uploads
    with httpx.Client(base_url=origin, trust_env=False) as client, _browser(tmp_path) as tab:
        doc = _saved_upload(tab, uploads, tmp_path, make_jpeg)
        assert client.post(f'/review/doc/{doc}/delete').status_code == 303
        # Replace the polled owner after dispatch but before the app sees the tombstone.
        tab.evaluate(f'window.device = {json.dumps(replacement == "device")}')
        tab.evaluate("""
            const fetchStatus = window.fetch, store = FinnCaptureStore;
            window.fetch = async (...args) => {
                const response = await fetchStatus(...args);
                if (args[0] === '/captures/' + captureId) {
                    const row = await readAck();
                    if (device) row.file = new File(['retained'], 'local.jpg');
                    else row.serverDocumentId++;
                    row.updatedAt = 'unchanged';
                    await store.putCapture(row);
                    const list = store.listCaptures;
                    store.listCaptures = () => { window.rendered = true; return list(); };
                }
                return response;
            };
            poll();
        """)
        tab.until('window.rendered')
        assert tab.evaluate('reads') == [['failed', None]]
        assert tab.evaluate('readAck().then(async r => [r.serverDocumentId, r.updatedAt, await r.file?.text()])') == [
            doc if replacement == 'device' else doc + 1, 'unchanged', 'retained' if replacement == 'device' else None]
        assert tab.evaluate('pagePosts') == 1 and replies.empty()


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
        assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted]")')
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
        assert tab.evaluate('!!document.querySelector("#results a[data-fn-motion=accepted]")')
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
        assert not tab.evaluate(f'document.querySelector(\'{held_row}\').hasAttribute("data-fn-motion")')
        assert '1 of 2 saved on server' in tab.evaluate('document.querySelector("#toast").innerText')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{held}").then(r => r.file.size)') == len(raw)
        _press(tab, held_row, touch)
        retry = f'#capture-status-list [data-capture-id="{held}"] button'
        tab.until(f'!!document.querySelector(\'{retry}\')')
        assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted]")')
        _press(tab, retry, touch)
        replay, release = replies.get(timeout=8)
        assert replay['replayed'] and replay['client_capture_id'] == held
        assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted]")')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{held}").then(r => r.file.size)') == len(raw)
        release.set()
        tab.until(f'FinnCaptureStore.getCapture("{held}").then(r => r.file === null)')
        tab.until('!!document.querySelector("#server-document-list [data-fn-motion=accepted]")')
        assert tab.evaluate('document.querySelector("#capture-center").hidden')
        assert replies.empty()


def _offline(tab, offline):
    tab.call('Network.emulateNetworkConditions', offline=offline, latency=0,
             downloadThroughput=-1, uploadThroughput=-1)
    tab.until('!navigator.onLine' if offline else 'navigator.onLine')


def _open_cached(tab, origin, path):
    # Chrome's controller fetches navigations in its own network context.
    worker, = [t for t in tab.call('Target.getTargets')['targetInfos']
               if t['type'] == 'service_worker' and t['url'] == origin + '/sw.js']
    port = tab.socket.remote_address[1]
    with connect(f'ws://127.0.0.1:{port}/devtools/page/{worker["targetId"]}', proxy=None, open_timeout=5) as sock:
        controller = _Tab(sock)
        controller.call('Network.enable')
        _offline(controller, True)
        _offline(tab, True)
        tab.call('Page.navigate', url=origin + path)
        tab.until(f'location.pathname === "{path}" && document.readyState === "complete"')
        assert not controller.evaluate('navigator.onLine')
        request, = [e['params']['requestId'] for e in controller.events if e['method'] == 'Network.requestWillBeSent'
                    and e['params']['request']['url'] == origin + path]
        assert any(e['method'] == 'Network.loadingFailed' and e['params']['requestId'] == request and
                   e['params']['errorText'] == 'net::ERR_INTERNET_DISCONNECTED' for e in controller.events)


def test_offline_processing_recovers_review_once_on_reconnect(uploads, app_env, tmp_path, make_jpeg):
    from app.db import engine, repo_documents
    from app.ingest.schemas import ExtractedReceipt

    origin, replies = uploads
    file = tmp_path / 'Generated.jpg'
    file.write_bytes(make_jpeg())
    with _browser(tmp_path) as tab:
        # Install the empty Processing shell before committing the capture.
        _submit(tab, origin, [file], touch=False, worker=False)
        ack, release = replies.get(timeout=8)
        doc, ident = ack['source_document_id'], ack['client_capture_id']
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE source_documents SET status='needs_review' WHERE id=?", (doc,))
            receipt = ExtractedReceipt(merchant='Generated', currency='CAD', total_cents=125,
                                       purchased_on='2026-06-13')
            repo_documents.insert_extraction(
                conn, source_document_id=doc, doc_kind='receipt', extracted_json=receipt.model_dump_json(),
                confidence=.5, external_id='', proposed_account_id=None, proposed_category_id=None,
                review_status='pending',
            )
        release.set()
        tab.until(f'FinnCaptureStore.getCapture("{ident}").then(r => !r.file && r.state === "needs_review")')
        tab.call('Network.enable')
        tab.call('Network.setCacheDisabled', cacheDisabled=True)
        tab.call('Page.addScriptToEvaluateOnNewDocument', source='''
            window.reads = [];
            document.addEventListener('htmx:beforeSend', ({detail}) => {
                detail.xhr.addEventListener('loadend', () => reads.push([detail.pathInfo.requestPath, detail.xhr.status]));
            });
        ''')
        _open_cached(tab, origin, '/processing')
        tab.until('window.reads?.length > 0')
        status = f'/processing/{doc}/status?capture_id={ident}'
        assert tab.evaluate('reads') == [[status, 0]]
        assert not tab.evaluate('!!document.querySelector("[data-server-document-id]")')
        assert 'Review status unavailable' in tab.evaluate('document.querySelector("#capture-status-list").innerText')
        _offline(tab, False)
        tab.until(f'performance.getEntriesByName("{origin}/captures/{ident}").length > 0')
        tab.until('document.querySelector("#capture-status-list a")?.innerText === "Review receipt"')
        assert tab.evaluate('window.review = document.querySelector("#capture-status-list a"); review.pathname').startswith(
            f'/processing/{doc}/review/'
        )
        _offline(tab, True)
        _offline(tab, False)
        # A second reconnect and a full poll interval must leave the resolved row alone.
        tab.evaluate('new Promise(resolve => setTimeout(resolve, 2200))')
        assert tab.evaluate('reads') == [[status, 0], [status, 200]]
        assert tab.evaluate('review === document.querySelector("#capture-status-list a")')
        assert tab.evaluate(f'FinnCaptureStore.getCapture("{ident}").then(r => r.state)') == 'needs_review'
        assert replies.empty()


def _predecessor_assets():
    from app.web.routes.pwa import STATIC_DIR

    # Portable cache-key regression, without a checkout of an older build.
    worker = (STATIC_DIR / 'sw.js').read_text().replace('__CACHE_VERSION__', 'legacy')
    worker = re.sub(r'/static/capture-outbox\.js[^"]*', '/static/capture-outbox.js', worker)
    return {'/sw.js': worker, '/static/capture-outbox.js': 'window.legacyOutbox = true;'}


def test_first_processing_retry_under_predecessor_worker(uploads, legacy_assets, app_env, tmp_path):
    from app.db import engine, repo_documents
    from app.web.routes.pwa import STATIC_DIR, static_assets_version

    origin, _ = uploads
    legacy_assets.update(_predecessor_assets())
    path = '/static/capture-outbox.js'
    current = (STATIC_DIR / 'capture-outbox.js').read_text()
    with _browser(tmp_path) as tab:
        tab.call('Network.enable')
        tab.call('Network.setCacheDisabled', cacheDisabled=True)
        # A static page can install the old worker without preloading any new shell scripts.
        tab.call('Page.navigate', url=origin + '/static/capture-store.js')
        tab.until('location.pathname === "/static/capture-store.js" && document.readyState === "complete"')
        tab.evaluate('navigator.serviceWorker.register("/sw.js").then(() => true)')
        tab.until('!!navigator.serviceWorker.controller')
        old = legacy_assets.pop(path)
        assert old != current
        assert tab.evaluate(f'caches.match("{path}").then(r => r.text())') == old
        # Only the page fallback drops search parameters. Static lookups must not.
        assert tab.evaluate(f'fetch("{path}").then(r => r.text())') == old
        assert tab.evaluate(f'fetch("{path}?probe").then(r => r.text())') == current
        with engine.write_tx(app_env) as conn:
            doc = repo_documents.insert_source_document(
                conn, kind='receipt', original_name='Generated.jpg', storage_ref='generated',
                sha256='f' * 64, mime_type='image/jpeg',
            )
            repo_documents.record_extraction_failure(conn, doc, reason='generated', attempts=3)
        # Keep the old controller through this fresh navigation and real POST.
        tab.call('Page.navigate', url=origin + '/processing')
        tab.until('document.readyState === "complete" && !!document.querySelector(".failed button")')
        assert tab.evaluate('!!navigator.serviceWorker.controller')
        assert tab.evaluate('caches.keys()') == ['finn-nancy-legacy']
        assert tab.evaluate('document.querySelector(".failed button").getAttribute("hx-swap")') == 'none'
        tab.click('document.querySelector(".failed button")')
        tab.until('!document.querySelector(".htmx-request")')
        with engine.read_conn(app_env) as conn:
            saved = repo_documents.get_document(conn, doc)
            assert saved is not None and saved['status'] == 'staged'
        tab.until('!!document.querySelector("#server-document-list .doc-status[hx-trigger^=every]")')
        assert not tab.evaluate('!!window.legacyOutbox || !!document.querySelector(".failed")')
        script = tab.evaluate("document.querySelector('script[src*=\"capture-outbox.js\"]').src")
        assert any(e['method'] == 'Network.responseReceived' and e['params']['type'] == 'Script'
                   and e['params']['response']['url'] == script and e['params']['response']['fromServiceWorker']
                   for e in tab.events)
        assert tab.evaluate(f'fetch("{script}").then(r => r.text())') == current
        assert tab.evaluate(f'caches.match("{path}").then(r => r.text())') == old

        legacy_assets.clear()
        tab.evaluate('window.oldWorker = navigator.serviceWorker.controller; navigator.serviceWorker.ready.then(r => r.update());')
        tab.until('navigator.serviceWorker.controller !== oldWorker && navigator.serviceWorker.controller?.state === "activated"')
        assert tab.evaluate('caches.keys()') == ['finn-nancy-' + static_assets_version(STATIC_DIR)]
        assert tab.evaluate(f'caches.match("{script}").then(r => r.text())') == current
        _open_cached(tab, origin, '/upload')
        tab.until('!!document.querySelector("[data-capture-picker][data-show-when-bound]:not([hidden])")')
        assert tab.evaluate("document.querySelector('script[src*=\"capture-outbox.js\"]').src") == script


@pytest.mark.parametrize('retire_button', [False, True])
def test_retry_refreshes_the_entire_run_and_resumes_one_poller(uploads, app_env, tmp_path, retire_button):
    from app.db import engine, repo_documents, repo_import_runs

    origin, _ = uploads
    with engine.write_tx(app_env) as conn:
        run = repo_import_runs.create(conn)
        for index, status in enumerate(('staged' if retire_button else 'processed', 'staged')):
            doc = repo_documents.insert_source_document(
                conn, kind='statement', original_name=f'Synthetic {index}.pdf',
                storage_ref=f'generated-{index}', sha256=f'{index + 100:064x}',
                mime_type='application/pdf', status=status,
            )
            conn.execute('UPDATE source_documents SET import_run_id=? WHERE id=?', (run, doc))
            if index == 0:
                sibling = doc
        repo_documents.record_extraction_failure(conn, doc, reason='generated', attempts=3)
    with _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=1280, height=900, mobile=False, deviceScaleFactor=1)
        tab.call('Page.navigate', url=f'{origin}/imports/runs/{run}')
        tab.until('document.readyState === "complete" && !!document.querySelector("#run-status button")')
        assert tab.evaluate('document.querySelectorAll("[hx-trigger^=every]").length') == int(retire_button)
        if retire_button:
            tab.call('Fetch.enable', patterns=[{'urlPattern': f'{origin}/documents/{doc}/retry'}])
            tab.evaluate('window.oldRun = document.getElementById("run-status"); true')
        tab.click('document.querySelector("#run-status button")')
        if retire_button:
            # The last poll settles the sibling and retires the button while
            # its POST is in flight. The new rollup has stopped polling.
            tab.until('!!oldRun.querySelector("button[aria-busy=true]")')
            with engine.write_tx(app_env) as conn:
                conn.execute("UPDATE source_documents SET status='processed' WHERE id=?", (sibling,))
            tab.until('!oldRun.isConnected && !document.querySelector("[hx-trigger^=every]")')
            request, = [e['params'] for e in tab.events if e['method'] == 'Fetch.requestPaused']
            assert request['request']['method'] == 'POST'
            tab.call('Fetch.continueRequest', requestId=request['requestId'])
        tab.until('!document.querySelector("#run-status button")')
        assert tab.evaluate('document.querySelector("#run-status .settled strong")?.innerText') == 'Synthetic 0.pdf'
        assert tab.evaluate('document.querySelector("#run-status .working strong")?.innerText') == 'Synthetic 1.pdf'
        assert tab.evaluate('[...document.querySelectorAll("[hx-trigger^=every]")].map(e => e.getAttribute("hx-get"))') == [
            f'/imports/runs/{run}/status'
        ]
        assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted]")')
        with engine.write_tx(app_env) as conn:
            assert conn.execute('SELECT status FROM source_documents WHERE id=?', (doc,)).fetchone()[0] == 'staged'
            conn.execute("UPDATE source_documents SET status='processed' WHERE id=?", (doc,))
        tab.until('document.querySelectorAll("#run-status .settled").length === 2')
        assert not tab.evaluate('!!document.querySelector("[hx-trigger^=every]")')
        tab.sample('run-settled')


def test_browser_import_click_stages_without_a_confirmation_page(uploads, tmp_path):
    from tests.test_structured_import_api import CSV

    origin, _ = uploads
    statement = tmp_path / 'Generated.csv'
    statement.write_bytes(CSV)
    with _browser(tmp_path) as tab:
        tab.call('Page.navigate', url=origin + '/review/import')
        tab.until('document.readyState === "complete" && !!document.querySelector("button[value=import]")')
        root = tab.call('DOM.getDocument')['root']['nodeId']
        field = tab.call('DOM.querySelector', nodeId=root, selector='main [name=file]')['nodeId']
        tab.call('DOM.setFileInputFiles', nodeId=field, files=[str(statement)])
        tab.evaluate('''const form = document.querySelector("main [name=file]").form;
          Object.entries({account_id:'3', currency_column:'currency', pending_column:'pending'})
            .forEach(([key,value]) => form.elements[key].value = value)''')
        tab.click('document.querySelector("button[value=import]")')
        tab.until('document.querySelector("#workspace-content .fn-status")?.innerText.trim() === "confirmed"')
        assert '2 staged' in tab.evaluate('document.querySelector("main").innerText')
        assert not tab.evaluate('!!document.querySelector("[name=expected_revision]")')


def test_statement_mapping_changes_eligibility_during_motion(uploads, tmp_path):
    origin, _ = uploads
    with _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=390, height=844, mobile=True, deviceScaleFactor=1)
        tab.call('Page.navigate', url=origin + '/review/import')
        tab.until('document.readyState === "complete" && !!document.querySelector("[data-structured-import-format]")')
        tab.sample('statement-entry')
        tab.evaluate('''window.mapping = document.querySelector("[data-structured-import-format]");
            window.changeMapping = kind => {
              mapping.value = kind;
              mapping.dispatchEvent(new Event("change", {bubbles:true}));
              const data = new FormData(mapping.form);
              return [data.has("amount_column"), data.has("closing_balance"),
                      mapping.form.getAnimations().some(a => a.id === "fn-presence")];
            }; true''')
        assert tab.evaluate('changeMapping("ofx")') == [False, True, True]
        assert tab.evaluate('changeMapping("mapped_csv")')[:2] == [True, True]
        tab.call('Emulation.setEmulatedMedia', features=[{'name': 'prefers-reduced-motion', 'value': 'reduce'}])
        assert tab.evaluate('changeMapping("ofx")') == [False, True, False]
        assert tab.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert tab.evaluate('changeMapping("mapped_csv")') == [True, True, False]
        statement = tmp_path / 'Synthetic.csv'
        statement.write_bytes(
            b'date,description,amount,currency,pending,fitid\n'
            b'2026-06-10,Synthetic,-10.00,CAD,posted,generated-1\n'
        )
        root = tab.call('DOM.getDocument')['root']['nodeId']
        field = tab.call('DOM.querySelector', nodeId=root, selector='main [name=file]')['nodeId']
        tab.call('DOM.setFileInputFiles', nodeId=field, files=[str(statement)])
        tab.evaluate('''Object.entries({account_id:'3', currency_column:'currency', pending_column:'pending',
          fitid_column:'fitid', period_start_on:'2026-06-01', period_end_on:'2026-06-30',
          statement_issued_on:'2026-07-01', opening_balance:'100.00', closing_balance:'90.00'
        }).forEach(([key,value]) => mapping.form.elements[key].value = value)''')
        tab.click('mapping.form.querySelector("button")')
        tab.until('!!document.querySelector("[name=expected_revision]")')
        assert tab.evaluate('document.querySelector(".fn-table-wrap .fn-money").textContent') == '-$10.00'
        assert tab.evaluate('document.documentElement.scrollWidth <= innerWidth')
        tab.sample('statement-preview')
        tab.click('document.querySelector("[name=expected_revision]").form.querySelector("button")')
        tab.until('document.querySelector("#workspace-content .fn-status")?.innerText.trim() === "confirmed"')
        assert not tab.evaluate('!!document.querySelector("[name=expected_revision]")')
        assert 'Rows staged.' in tab.evaluate('document.querySelector("main [role=status]").innerText')

@pytest.mark.parametrize('lose_reply', [False, True])
def test_processing_retry_keeps_source_and_stops_when_file_is_gone(uploads, app_env, tmp_path, lose_reply):
    from app.db import engine, repo_documents
    from app.web.processing import file_key

    origin, _ = uploads
    with engine.write_tx(app_env) as conn:
        doc = repo_documents.insert_source_document(
            conn, kind='receipt', original_name='Synthetic.jpg', storage_ref='generated',
            sha256='f' * 64, mime_type='image/jpeg',
        )
        repo_documents.record_extraction_failure(conn, doc, reason='generated', attempts=3)
        source = file_key(repo_documents.processing_document(conn, doc))
    url = f'{origin}/processing?file_id={doc}&source={source}#returned-file'
    with _browser(tmp_path) as tab:
        tab.call('Page.navigate', url=url)
        tab.until('document.readyState === "complete" && !!document.querySelector("#returned-file button")')
        tab.evaluate('window.selectedFile = document.querySelector("#returned-file"); true')
        if lose_reply:
            tab.call('Network.enable')
            tab.call('Network.setBlockedURLs', urls=[f'{origin}/processing/{doc}/status*'])
            tab.call('Fetch.enable', patterns=[{
                'urlPattern': f'{origin}/documents/{doc}/retry', 'requestStage': 'Response',
            }])
        tab.click('selectedFile.querySelector("button")')
        if lose_reply:
            for _ in range(100):
                tab.evaluate('true')
                if any(e['method'] == 'Fetch.requestPaused' for e in tab.events):
                    break
                time.sleep(.05)
            request, = [e['params'] for e in tab.events if e['method'] == 'Fetch.requestPaused']
            assert request['responseStatusCode'] == 200
            tab.call('Fetch.failRequest', requestId=request['requestId'], errorReason='Failed')
            tab.until('selectedFile.querySelector("[role=alert]")?.innerText.includes("Reload this page")')
            assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted]")')
            tab.call('Network.setBlockedURLs', urls=[])
            tab.call('Page.reload', ignoreCache=True)
            tab.until('document.readyState === "complete" && !!document.querySelector("#returned-file [hx-trigger^=every]")')
            tab.evaluate('window.selectedFile = document.querySelector("#returned-file"); true')
            assert sum(e['method'] == 'Fetch.requestPaused' for e in tab.events) == 1
        tab.until('!!document.querySelector("#returned-file [hx-trigger^=every]")')
        assert tab.evaluate('selectedFile === document.querySelector("#returned-file")')
        assert tab.evaluate('location.href') == url
        assert tab.evaluate('selectedFile.querySelector(".doc-status").getAttribute("hx-get")') == (
            f'/processing/{doc}/status?source={source}'
        )
        assert not tab.evaluate('!!document.querySelector("[data-fn-motion=accepted]")')
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE source_documents SET storage_ref='replacement' WHERE id=?", (doc,))
        tab.until('selectedFile.innerText.includes("File no longer available")')
        assert not tab.evaluate('!!selectedFile.querySelector("[hx-trigger]")')
