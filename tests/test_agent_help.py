from __future__ import annotations

import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings


HELP_PATH = '/api/help'
LEGACY_TOKEN = 'synthetic-agent-help-key'
NAMED_TOKEN = 'H' * 43


@pytest.fixture
def help_client(tmp_path, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'never-created.sqlite'))
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('READ_ONLY', 'true')
    monkeypatch.setenv('API_TOKEN', LEGACY_TOKEN)
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({
        'bookkeeping': hashlib.sha256(NAMED_TOKEN.encode()).hexdigest(),
    }))
    get_settings.cache_clear()
    from app.web.app import create_app

    # No lifespan, migrations, provider I/O, or ledger required for discovery.
    client = TestClient(create_app())
    try:
        yield client
        assert not (tmp_path / 'never-created.sqlite').exists()
    finally:
        client.close()
        get_settings.cache_clear()


def test_agent_help_serves_a_usable_guide_without_a_ledger(help_client):
    def fetch(token):
        response = help_client.get(HELP_PATH, headers={'Authorization': f'Bearer {token}'})
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['x-fn-caller'] == 'api'
        return response.json()

    guide = fetch(NAMED_TOKEN)
    assert fetch(LEGACY_TOKEN) == guide
    assert guide['guide_version'] == 2
    assert LEGACY_TOKEN not in str(guide) and NAMED_TOKEN not in str(guide)
    assert 'never-created.sqlite' not in str(guide)
    assert '## Daily routine' in guide['guide_markdown']
    assert '## When to stop' in guide['guide_markdown']

    schema = help_client.get(guide['openapi_path'])
    assert schema.status_code == 200
    paths = schema.json()['paths']
    assert 'get' in paths[HELP_PATH]
    route_rows = re.findall(r'^\| `(GET|POST) (/[^` ]+)` \|', guide['guide_markdown'], re.M)
    assert ('GET', '/api/finance/transactions') in route_rows
    assert ('POST', '/actions/{proposal_id}/approve') in route_rows
    for method, path in route_rows:
        assert method.lower() in paths[path], (method, path)


def test_agent_help_requires_a_valid_bearer(help_client, monkeypatch):
    assert help_client.get(HELP_PATH).status_code == 401
    assert help_client.get(HELP_PATH, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    duplicate = [('Authorization', f'Bearer {LEGACY_TOKEN}')] * 2
    assert help_client.get(HELP_PATH, headers=duplicate).status_code == 401

    monkeypatch.delenv('API_TOKEN')
    monkeypatch.delenv('API_CLIENT_TOKEN_DIGESTS')
    get_settings.cache_clear()
    assert help_client.get(HELP_PATH).status_code == 503
