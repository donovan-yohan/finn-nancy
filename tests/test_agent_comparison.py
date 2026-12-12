"""A keyed client follows the same two frozen statements as the household."""
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_period_policy, repo_period_statements
from tests.test_month_comparison import MONTH, PRIOR, freeze, reopen, seed_pair

PATH = f'/api/period-statements/{MONTH}/compare'


@pytest.fixture
def agent(empty_db, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DB_PATH', empty_db)
    monkeypatch.setenv('READ_ONLY', 'true')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('API_TOKEN', 'synthetic-comparison')
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({
        'reports': hashlib.sha256(('R' * 43).encode()).hexdigest(),
    }))
    get_settings.cache_clear()
    from app.web.app import create_app
    client = TestClient(create_app(), headers={'Authorization': 'Bearer synthetic-comparison'})
    try:
        yield client
    finally:
        client.close()
        get_settings.cache_clear()


def test_compare_and_follow_exact_evidence(agent, empty_db, monkeypatch):
    pins = seed_pair(empty_db)
    with monkeypatch.context() as patch:
        patch.setattr(repo_period_statements, 'load_period_evidence',
                      lambda *a, **kw: pytest.fail('read the live ledger'))
        response = agent.get(PATH)
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        pair = response.json()
        assert pair['currency'] == 'CAD'
        assert pair['income_change_cents'] == 501717
        assert pair['net_money_out_change_cents'] == -15245
        for side, month, income, out in [('previous', PRIOR, 123, 246055), ('selected', MONTH, 501840, 230810)]:
            item = pair[side]
            assert (item['month'], item['income_cents'], item['net_money_out_cents']) == (month, income, out)
            assert item['close']['state'] == 'closed_with_exceptions'
            assert item['exceptions'][0]['acknowledgement_actor'] == 'fixture'
            assert item['evidence_path'] == pins[month].replace('/statements/', '/api/period-statements/')
            detail = agent.get(item['evidence_path'], headers={'Authorization': 'Bearer ' + 'R' * 43})
            assert detail.status_code == 200 and detail.headers['cache-control'] == 'no-store'
            pinned = detail.json()
            report = pinned['statement']
            assert pinned['exceptions'] == item['exceptions']
            assert pinned['snapshot']['created_by'] == 'fixture'
            assert pinned['snapshot']['reason'] == 'freeze synthetic month'
            assert pinned['snapshot']['created_at']
            assert pinned['snapshot']['id'] == item['close']['snapshot_id']
            assert report['close'] == item['close']
            ids = report['household']['net_money_out']['evidence']['row_ids']
            assert ids and set(ids) <= {row['row_id'] for row in report['rows']}
            if month == PRIOR:
                assert len(ids) == 2
    reopen(empty_db, PRIOR)
    assert agent.get(PATH).status_code == 409
    freeze(empty_db, PRIOR, exception=True, key='replacement')
    stale = pair['previous']['evidence_path']
    assert agent.get(stale).status_code == 409
    assert agent.get(PATH).json()['previous']['evidence_path'] != stale
    assert agent.get(stale, headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_agent_pin_preserves_original_acknowledgement(agent, empty_db):
    seed_pair(empty_db)
    original = agent.get(PATH).json()['previous']
    with engine.write_tx(empty_db) as conn:
        item, = repo_period_policy.list_current_exceptions(conn, PRIOR)
        repo_period_policy.withdraw_acknowledgement(conn, item['acknowledgement_id'], actor='fixture',
                                                   reason='later review', operation_key='fixture:withdraw')
        later = repo_period_policy.acknowledge_exception(conn, item['id'], actor='Later reviewer',
                                                        reason='later review', operation_key='fixture:later')
    pin = agent.get(original['evidence_path']).json()
    exception, = pin['exceptions']
    assert exception['id'] in pin['statement']['close']['exception_ids']
    assert exception['acknowledgement_id'] in pin['statement']['close']['acknowledgement_ids']
    assert exception['acknowledgement_id'] != later['id']
    assert exception['acknowledgement_actor'] == 'fixture'


def test_comparison_refuses_incomplete_or_mixed_currency_pairs(agent, empty_db):
    assert agent.get(PATH, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert agent.get('/api/period-statements/2026-13/compare').status_code == 400
    freeze(empty_db, MONTH)
    assert agent.get(PATH).status_code == 409
    freeze(empty_db, PRIOR, currency='USD')
    refusal = agent.get(PATH)
    assert refusal.status_code == 409 and 'previous' not in refusal.json()
