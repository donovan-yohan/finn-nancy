from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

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
    assert guide['guide_version'] == 3
    assert LEGACY_TOKEN not in str(guide) and NAMED_TOKEN not in str(guide)
    assert 'never-created.sqlite' not in str(guide)
    assert '## Daily routine' in guide['guide_markdown']
    assert '## When to stop' in guide['guide_markdown']
    source = Path(__file__).resolve().parents[1] / 'app/api/finance_agent_guide.md'
    assert guide['guide_markdown'] == source.read_text(encoding='utf-8')
    for link in re.findall(r'\]\((\.\./[^)#]+)', guide['guide_markdown']):
        assert (source.parent / link).is_file(), link

    schema = help_client.get(guide['openapi_path'])
    assert schema.status_code == 200
    paths = schema.json()['paths']
    assert 'get' in paths[HELP_PATH]
    route_rows = re.findall(r'^\| `(GET|POST) (/[^` ]+)` \|', guide['guide_markdown'], re.M)
    assert ('GET', '/api/finance/transactions') in route_rows
    assert ('POST', '/actions/{proposal_id}/approve') in route_rows
    for method, path in route_rows:
        assert method.lower() in paths[path], (method, path)


def _operations(router):
    # FastAPI can defer router inclusion. Include hidden HTTP routes and sockets,
    # not just the routes which happened to make it into OpenAPI.
    for route in router.routes:
        if isinstance(route, APIRoute):
            for method in route.methods:
                yield f'{method} {route.path_format}'
        elif isinstance(route, APIWebSocketRoute):
            yield f'WS {route.path_format}'
        elif hasattr(route, 'original_router'):
            yield from _operations(route.original_router)
        elif (isinstance(route, Mount) and route.path == '/static'
              and type(route.app) is StaticFiles):
            continue
        elif (type(route) is Route and route.path == '/openapi.json' and route.name == 'openapi'
              and route.endpoint.__module__ == 'fastapi.applications'):
            continue
        else:
            raise AssertionError(f'Use a documented FastAPI router for {route!r}')


def test_every_operation_has_agent_instructions_and_readback(help_client):
    response = help_client.get(HELP_PATH, headers={'Authorization': f'Bearer {LEGACY_TOKEN}'})
    workflows = response.json()['workflows']
    documented = set()
    for task, workflow in workflows.items():
        assert workflow['operations'], task
        assert workflow['start'].startswith('GET '), task
        assert workflow['verify'].strip(), task
        for key, instruction in workflow['operations'].items():
            assert instruction.strip() and key not in documented, (task, key)
            documented.add(key)
    schema = help_client.app.openapi()['paths']
    assert {workflow['start'] for workflow in workflows.values()} <= documented
    assert documented == set(_operations(help_client.app))
    assert {key for key in documented if not key.startswith('WS ')} == {
        f'{method.upper()} {path}' for path, methods in schema.items() for method in methods
    }
    assert workflows['compare_months']['start'] == 'GET /api/period-statements/{month}/compare'
    assert 'operation_key' in workflows['review_activity']['operations']['POST /api/activity/review']
    assert 'account holder' in workflows['connections']['handoff']


def test_agent_help_requires_a_valid_bearer(help_client, monkeypatch):
    assert help_client.get(HELP_PATH).status_code == 401
    assert help_client.get(HELP_PATH, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    duplicate = [('Authorization', f'Bearer {LEGACY_TOKEN}')] * 2
    assert help_client.get(HELP_PATH, headers=duplicate).status_code == 401

    monkeypatch.delenv('API_TOKEN')
    monkeypatch.delenv('API_CLIENT_TOKEN_DIGESTS')
    get_settings.cache_clear()
    assert help_client.get(HELP_PATH).status_code == 503


@pytest.mark.parametrize('kind', ['route', 'mount'])
def test_undocumented_non_router_paths_fail_the_gate(help_client, kind):
    app = help_client.app
    if kind == 'route':
        app.add_route('/untracked', lambda request: None, methods=['POST'], include_in_schema=False)
    else:
        app.mount('/untracked', FastAPI())
    with pytest.raises(AssertionError, match='untracked'):
        list(_operations(app))


def test_agent_help_explains_document_scope_and_ledger_effects(help_client):
    response = help_client.get(HELP_PATH, headers={'Authorization': f'Bearer {NAMED_TOKEN}'})
    ops = {key: value for task in response.json()['workflows'].values() for key, value in task['operations'].items()}
    assert 'Location' in ops['POST /review/import/preview']
    assert '/captures' in ops['POST /upload']
    for action in ('rerun', 'unreconcile'):
        assert 'whole document' in ops['POST /recon/doc/{doc_id}/' + action]
    assert 'delete' in ops['POST /recon/doc/{doc_id}/unreconcile']
    assert 'ledger' in ops['POST /recon/positive/line/{line_id}/recover']
    decision = ops['POST /connections/data/decision/{subject_id}']
    for term in ('match', 'new', 'exclude', 'revoke', 'primary', 'acknowledge_candidates'):
        assert term in decision
