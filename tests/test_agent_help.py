from __future__ import annotations

import asyncio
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
ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'app/api/finance_agent_guide.md'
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
    assert guide['guide_version'] == 16
    assert f"guide version {guide['guide_version']}" in guide['guide_markdown']
    assert LEGACY_TOKEN not in str(guide) and NAMED_TOKEN not in str(guide)
    assert 'never-created.sqlite' not in str(guide)
    assert '## Daily routine' in guide['guide_markdown']
    assert '## When to stop' in guide['guide_markdown']
    instructions = guide['guide_markdown']
    coverage = 'GET /api/finance/coverage'
    assert coverage in instructions and 'posting.sources' in instructions
    assert coverage in guide['workflows']['transactions']['operations']
    report = guide['workflows']['household_month']
    assert report['start'] == 'GET /api/finance/month'
    assert 'cash_account' in report['operations'][report['start']]
    assert 'revision' in report['verify']
    assert 'GET /api/finance/month?month=YYYY-MM' in instructions
    assert 'docs/MONTHLY_REPORT.md' in instructions
    assert 'action=import' in instructions and 'action=import' in guide['workflows']['import_statement']['operations']['POST /review/import/preview']
    setup = guide['workflows']['setup']
    assert setup['start'] == 'GET /api/setup'
    assert 'GET /api/setup?month=YYYY-MM' in instructions
    assert 'GET /api/setup/members/{member_id}' in instructions
    assert 'Never replay an uncertain' in instructions and 'lost reply' in setup['verify']
    assert 'does not revoke provider access' in instructions
    assert instructions.index('POST /connections/data/disconnect') < instructions.index('`granted=false`')
    assert 'unproven card sign' in instructions
    assert 'not which request caused it' in instructions
    assert 'can_attach=true' in instructions and 'statement_evidence' in instructions
    assert 'opaque `next_page`' in instructions
    assert 'discard partial results' in instructions and 'unread pages' in instructions
    assert '`status=tie`' in instructions and '`blocked_by=tie`' in instructions
    assert '`manual_adjustment`' in instructions and '`evidence_gap`' in instructions
    close = guide['workflows']['close_month']['operations']['GET /api/close/{month}']
    for field in ('exceptions[].evidence.blocked_by', 'locked_assertions[].blocked_by'):
        assert field in instructions and field in close
    assert 'exception_token' in instructions
    review = guide['workflows']['review_documents']['operations']
    assert 'can_attach=true' in review['POST /review/{extraction_id}/attach']
    assert 'period_locked' in review['GET /api/review/documents/{doc_id}']
    for task, readback, field in (
        ('connections', 'GET /connections/data/overview', 'connections[].id'),
        ('connections', 'POST /connections/data/auto-sync', 'expected_access_revision'),
        ('capture', 'POST /api/import-runs', 'status_href'),
        ('capture', 'GET /api/import-runs/{run_id}', 'detail_href'),
        ('import_statement', 'POST /api/structured-imports/recover', 'sha256'),
        ('category_review', 'GET /api/backlog', 'unread pages'),
        ('category_review', 'GET /api/backlog/requests/{operation_key}', 'status_href'),
        ('reconcile', 'GET /api/reconcile/decisions', 'blocked_by'),
        ('close_month', 'GET /api/close/{month}', 'evidence_gap'),
        ('reconcile', 'GET /api/reconcile/assertions/{account_id}/{asof_date}', 'adjustment'),
        ('bank_feed', 'GET /api/bank-feed/alerts/{alert_id}', 'review_at_revision'),
        ('bank_feed', 'GET /api/bank-feed/late-receipts', 'receipt_token'),
    ):
        assert field in guide['workflows'][task]['operations'][readback]
        assert readback in guide['guide_markdown'] and field in guide['guide_markdown']
    assert guide['guide_markdown'] == GUIDE.read_text(encoding='utf-8')

    schema = help_client.get(guide['openapi_path'])
    assert schema.status_code == 200
    paths = schema.json()['paths']
    assert 'get' in paths[HELP_PATH]
    route_rows = re.findall(r'^\| `([A-Z]+) (/[^` ]+)` \|', guide['guide_markdown'], re.M)
    assert ('GET', '/api/finance/transactions') in route_rows
    assert ('POST', '/actions/{proposal_id}/approve') in route_rows
    for method, path in route_rows:
        assert method.lower() in paths[path], (method, path)


def test_agent_help_distinguishes_purchase_annotations_from_exact_offers(help_client):
    response = help_client.get(HELP_PATH, headers={'Authorization': f'Bearer {NAMED_TOKEN}'})
    assert response.status_code == 200
    guide = response.json()
    report = guide['workflows']['household_month']
    path = '/api/finance/transactions/{transaction_id}/metadata'
    sections = re.split(r'^#{2,3} ', guide['guide_markdown'], flags=re.M)
    instructions = next(section for section in sections if path in section)
    assert 'metric=metadata' in report['operations'][report['start']]
    inspect = report['operations'][f'GET {path}']
    write = report['operations'][f'POST {path}']
    for section, fields in (
        (inspect, ('metadata_href', 'offer', 'allowed_fields', 'blocked_by', 'annotation_blockers.merchant',
                   'annotation_blockers.category_id', 'null', 'expense_categories')),
        (write, ('operation_key', 'expected_revision', 'split_id', 'action=annotate', 'provenance',
                 'kind', 'receipt', 'order', 'rule', 'reference', 'reason', 'action=set', 'can_undo', 'action=undo')),
        (report['verify'], ('actor', 'operation_key', 'history[].provenance', 'metadata_event_id', 'label_sources',
                            'effective labels', 'contributors', 'no_expense_categories', 'invalid_category',
                            '401', '403', '409', '422')),
    ):
        for field in fields:
            assert field in section, field
            assert field in instructions, field


def test_agent_guide_source_links_resolve():
    content = GUIDE.read_text(encoding='utf-8')
    links = re.findall(r'\]\(([^\s():#]+)(?:#[^\s)]*)?\)', content)
    assert links, 'guide should link to source-owned operator documentation'
    for link in links:
        target = (GUIDE.parent / link).resolve()
        assert target.is_relative_to(ROOT) and target.is_file(), link


@pytest.mark.parametrize(('source', 'guide_link'), [
    ('README.md', 'app/api/finance_agent_guide.md'),
    ('docs/REMOTE_API.md', '../app/api/finance_agent_guide.md'),
])
def test_operator_entrypoints_point_to_the_canonical_agent_guide(source, guide_link):
    content = (ROOT / source).read_text(encoding='utf-8')
    assert f']({guide_link})' in content
    assert '`fn api GET /api/help`' in content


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
    assert 'PDF' in ops['GET /api/structured-imports'] and 'Upload' in ops['GET /api/structured-imports']
    card = ops['POST /manage/cardholders/{card_last4}']
    for field in ('cardholder_id', 'account_id', 'display_name', 'expected_name', 'leading zeros'):
        assert field in card
    for action in ('approve', 'attach', 'reject'):
        assert 'receipt_token' in ops['POST /review/{extraction_id}/' + action]
    for action in ('approve-statement', 'reject'):
        instructions = ops['POST /review/{extraction_id}/' + action]
        assert 'statement_href' in instructions and 'period_locked' in instructions
    assert 'source_locator' in ops['GET /api/review/statements/{doc_id}']
    assert 'edit-approve' in ops['POST /actions/{proposal_id}/approve']
    assert 'booked' in ops['GET /api/queues/processing']
    assert 'txn_pin' in ops['GET /api/goals/{goal_id}/transactions/{txn_id}']
    assert 'can_generate' in ops['POST /insights/prose/generate']
    for action in ('confirm', 'promote', 'ignore'):
        assert 'expected_revision' in ops['POST /recon/line/{line_id}/' + action]
    assert 'expected_revision' in ops['POST /recon/doc/{doc_id}/assign-account']
    for action in ('edit', 'delete'):
        assert 'txn_pin' in ops['POST /txn/{txn_id}/' + action]
    assert '<id>:<incarnation>' in ops['POST /goals']
    assert '/captures' in ops['POST /upload']
    for action in ('rerun', 'unreconcile'):
        assert 'whole document' in ops['POST /recon/doc/{doc_id}/' + action]
    assert 'delete' in ops['POST /recon/doc/{doc_id}/unreconcile']
    assert 'ledger' in ops['POST /recon/positive/line/{line_id}/recover']
    decision = ops['POST /connections/data/decision/{subject_id}']
    for term in ('match', 'new', 'exclude', 'revoke', 'primary', 'acknowledge_candidates'):
        assert term in decision


@pytest.mark.parametrize('path', [
    '/api/category-targets/save', '/api/activity/views', '/api/account-groups', '/api/goals/funding/apply',
])
def test_invalid_json_commands_do_not_echo_private_fields(help_client, monkeypatch, path):
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    headers = {'Authorization': f'Bearer {NAMED_TOKEN}', 'Content-Type': 'application/json'}
    for raw in ('{"name":"Private test field"}', '{"amount":"Private test field","amount":"1"}'):
        result = help_client.post(path, content=raw, headers=headers)
        assert result.status_code == 422
        assert 'Private test field' not in result.text
        assert result.headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('failure, expected', [('oversize', 413), ('unfinished', 408)])
def test_private_command_refuses_incomplete_body_before_dispatch(help_client, monkeypatch, failure, expected):
    from app.api import private_json

    monkeypatch.setattr(private_json, 'COMMAND_TIMEOUT_S', 0.05)
    received = []
    statuses = []

    async def receive():
        received.append(True)
        if failure == 'unfinished':
            if len(received) == 1:
                return {'type': 'http.request', 'body': b'{"confirm":true}', 'more_body': True}
            await asyncio.Event().wait()
        if len(received) > 2:
            pytest.fail('read after the command exceeded its limit')
        return {'type': 'http.request', 'body': b' ' * (16384 if len(received) == 1 else 1), 'more_body': True}

    async def send(message):
        if message['type'] == 'http.response.start':
            statuses.append(message['status'])

    scope = {'type': 'http', 'http_version': '1.1', 'method': 'POST', 'scheme': 'http',
             'path': '/api/category-targets/save', 'query_string': b'', 'server': ('localhost', 80),
             'headers': [(b'authorization', f'Bearer {NAMED_TOKEN}'.encode()), (b'content-type', b'application/json')]}

    async def run():
        await asyncio.wait_for(help_client.app(scope, receive, send), timeout=2)

    asyncio.run(run())
    assert len(received) == 2 and statuses == [expected]
