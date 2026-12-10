"""Real child-process access records on a generated loopback-only workspace."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import httpx
import pytest


@pytest.mark.parametrize('entry', ['fn', 'asgi'])
def test_server_only_emits_route_template_access_records(sample_db, tmp_path, entry):
    root = Path(__file__).resolve().parents[1]
    cmd = ([str(Path(sys.executable).with_name('fn')), 'serve', '--addr', '127.0.0.1:0']
           if entry == 'fn' else [sys.executable, '-m', 'uvicorn', 'app.web.app:app', '--port', '0'])
    env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'PYTHONPATH': str(root),
           'DB_PATH': sample_db, 'DATA_DIR': str(tmp_path), 'STRICT_LOCAL_MODE': 'true',
           'LOCAL_LLM_BASE': 'http://127.0.0.1:0/v1', 'LLM_MAX_RETRIES': '0'}
    log = tmp_path / 'server.log'
    with log.open('wb') as stream:
        child = subprocess.Popen(cmd, cwd=tmp_path, env=env, stdout=stream, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            pattern = re.escape('Uvicorn running on http://127.0.0.1:') + r'(\d+)'
            while not (bound := re.search(pattern, log.read_text())):
                assert child.poll() is None and time.monotonic() < deadline, 'Generated server did not start'
                time.sleep(0.05)
            with httpx.Client(base_url=f'http://127.0.0.1:{bound[1]}', trust_env=False) as client:
                assert client.get('/activity', params={'q': 'generated-private-search'}).status_code == 200
                assert client.get('/activity/views/generated-private-id').status_code == 404
                assert client.get('/generated-private-path').status_code == 404
                assert client.request('PROPFIND', '/activity').status_code == 405
                assert client.post('/activity/views', data={'q': 'generated-private-body'}).status_code == 403
                shown = client.post('/activity/save-view', data={'q': 'generated-private-body'},
                                    headers={'Origin': str(client.base_url).rstrip('/')})
                assert shown.status_code == 200
                proof = re.search(r'name="confirmation" value="([0-9a-f]{64})"', shown.text)
                assert proof
                resumed = client.post('/activity/resume', data={'q': 'generated-private-body', 'confirmation': proof[1]},
                                      headers={'Origin': str(client.base_url).rstrip('/')})
                assert resumed.status_code == 200 and resumed.headers['cache-control'] == 'no-store'
                filtered = client.post('/activity/filter?selection=confirmed', data={'q': 'generated-private-live'},
                                       headers={'Origin': str(client.base_url).rstrip('/'), 'HX-Request': 'true'})
                assert filtered.status_code == 200 and filtered.headers['cache-control'] == 'no-store'
                denied = client.get('/generated-private-socket?q=generated-private-search', headers={
                    'Connection': 'Upgrade', 'Upgrade': 'websocket', 'Sec-WebSocket-Version': '13',
                    'Sec-WebSocket-Key': 'dGhlIHNhbXBsZSBub25jZQ=='})
                assert denied.status_code == 403
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
    output = log.read_text()
    assert 'generated-private' not in output.lower() and 'PROPFIND' not in output and proof[1] not in output
    events = [json.loads(line[line.index('{'):]) for line in output.splitlines() if '{"request_id":' in line]
    assert [(e['method'], e['route'], e['status_code']) for e in events if e['method'] != 'WEBSOCKET'] == [
        ('GET', '/activity', 200), ('GET', '/activity/views/{view_id}', 404),
        ('GET', '<unmatched>', 404), ('<other>', '/activity', 405), ('POST', '/activity/views', 403),
        ('POST', '/activity/save-view', 200), ('POST', '/activity/resume', 200), ('POST', '/activity/filter', 200)]
