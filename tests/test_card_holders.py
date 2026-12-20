"""Mapping a card's last four digits to a person.

Naming is a durable setting, never a precondition: an unnamed card must keep
reporting under a stable placeholder rather than blocking anything.
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_card_holders as repo


def _client(db_path: str, data_dir: str, monkeypatch) -> TestClient:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.delenv("PLAID_ORIGIN", raising=False)
    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.setenv("DATA_DIR", data_dir)
    get_settings.cache_clear()
    from app.web.app import create_app

    origin = "http://127.0.0.1:8080"
    return TestClient(create_app(), base_url=origin, headers={"Origin": origin})


def test_unknown_card_resolves_to_a_stable_placeholder(empty_db):
    with engine.read_conn(empty_db) as conn:
        assert repo.label_for(conn, "9002") == "Unassigned card ••9002"


def test_observing_a_card_is_idempotent(empty_db):
    with engine.write_tx(empty_db) as conn:
        repo.observe(conn, "9002")
        repo.observe(conn, "9002")
        repo.observe(conn, "9002")
    with engine.read_conn(empty_db) as conn:
        card, = repo.listing(conn)
        assert card["is_named"] is False


def test_register_classifies_only_the_scoped_observation_and_preserves_its_name(sample_db):
    with engine.write_tx(sample_db) as conn:
        account_key, = conn.execute(
            "SELECT incarnation FROM activity_reference_incarnations WHERE account_id=3"
        ).fetchone()
        repo.set_name(conn, "0007", "Generated default")
        repo.set_name(conn, "0007", "Generated local", account_id=3)
        default, local = sorted(repo.listing(conn), key=lambda card: card["id"])
        assert default["role"] is local["role"] is None
        fields = {"account_key": account_key, "card_last4": "0007", "role": "supplementary"}
        assert repo.register(conn, **fields) == repo.Registration(local["id"], already_registered=False)
        before = conn.total_changes
        assert repo.register(conn, **fields) == repo.Registration(local["id"], already_registered=True)
        with pytest.raises(ValueError):
            repo.register(conn, **(fields | {"role": "primary"}))
        assert conn.total_changes == before
        repo.observe(conn, "0007", account_id=3)
    with engine.read_conn(sample_db) as conn:
        assert sorted(repo.listing(conn), key=lambda card: card["id"]) == [
            default, local | {"role": "supplementary"}
        ]
        assert repo.label_for(conn, "0007", account_id=3) == "Generated local"
        assert repo.label_for(conn, "0007") == "Generated default"


def test_new_statement_card_never_borrows_another_accounts_name_or_role(sample_db):
    with engine.write_tx(sample_db) as conn:
        other = conn.execute("INSERT INTO accounts(name, kind) VALUES ('Generated second', 'credit')").lastrowid
        key, = conn.execute('SELECT incarnation FROM activity_reference_incarnations WHERE account_id=3').fetchone()
        repo.register(conn, account_key=key, card_last4="0007", role="primary")
        repo.set_name(conn, "0007", "Generated local", account_id=3)
        repo.observe_section(conn, "0007", account_id=None)
        assert len(repo.listing(conn)) == 1
        repo.observe_section(conn, "0007", account_id=other)
        repo.observe_section(conn, "0007", account_id=other)
        assert len(repo.listing(conn)) == 2
        observed, = [r for r in repo.listing(conn) if r["account_id"] == other]
        assert not observed["is_named"] and observed["role"] is None
        assert repo.label_for(conn, "0007", account_id=other) == repo.unassigned_label("0007")
        assert repo.label_for(conn, "0007", account_id=3) == "Generated local"


def test_card_role_constraints_bind_one_primary_to_its_exact_scoped_holder(sample_db):
    with engine.write_tx(sample_db) as conn:
        def observe(account, suffix):
            repo.observe(conn, suffix, account_id=account)
            return conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        other = conn.execute("INSERT INTO accounts(name, kind) VALUES ('Generated second', 'credit')").lastrowid
        first = observe(3, "0007")
        second = observe(3, "0010")
        default = observe(None, "0007")
        sibling = observe(other, "0007")
        sql = "INSERT INTO card_roles(cardholder_id, account_id, role) VALUES (?, ?, ?)"
        conn.execute(sql, (first, 3, "primary"))
        for invalid in [(first, 3, "supplementary"), (second, 3, "primary"), (second, 3, "secondary"),
                        (default, 3, "supplementary"), (default, None, "primary"), (second, other, "supplementary")]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql, invalid)
        conn.execute(sql, (second, 3, "supplementary"))
        conn.execute(sql, (sibling, other, "primary"))
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_registration_needs_a_transaction_and_allows_multiple_supplementary_cards(sample_db):
    with engine.read_conn(sample_db) as conn:
        account, = repo.card_accounts(conn)
        with pytest.raises(RuntimeError, match="transaction"):
            repo.register(conn, account_key=account["account_key"], card_last4="0012", role="primary")
    with engine.write_tx(sample_db) as conn:
        for suffix in ("0012", "0056"):
            repo.register(conn, account_key=account["account_key"], card_last4=suffix, role="supplementary")
    with engine.read_conn(sample_db) as conn:
        assert [(card["card_last4"], card["role"]) for card in repo.listing(conn)] == [
            ("0012", "supplementary"), ("0056", "supplementary")]


def test_naming_a_card_changes_its_label(empty_db):
    with engine.write_tx(empty_db) as conn:
        repo.observe(conn, "9001")
        repo.set_name(conn, "9001", "Sample Member A")
    with engine.read_conn(empty_db) as conn:
        assert repo.label_for(conn, "9001") == "Sample Member A"
        card, = repo.listing(conn)
        assert card["is_named"] is True


def test_renaming_replaces_rather_than_duplicates(empty_db):
    with engine.write_tx(empty_db) as conn:
        repo.set_name(conn, "9001", "Sample Member A")
        repo.set_name(conn, "9001", "Sample Member A Updated")
    with engine.read_conn(empty_db) as conn:
        listing = repo.listing(conn)
    assert len(listing) == 1
    assert listing[0]["display_name"] == "Sample Member A Updated"


def test_a_malformed_card_is_ignored_not_raised_on_observe(empty_db):
    with engine.write_tx(empty_db) as conn:
        repo.observe(conn, "no")
        repo.observe(conn, "")
    with engine.read_conn(empty_db) as conn:
        assert repo.listing(conn) == []


def test_manage_lists_cards_and_accepts_a_name(empty_db, tmp_path, monkeypatch):
    with engine.write_tx(empty_db) as conn:
        repo.observe(conn, "9002")
    client = _client(empty_db, str(tmp_path / "data"), monkeypatch)

    body = client.get("/manage").text
    assert "Cardholders" in body
    assert "••9002" in body
    assert "without a name" in body

    response = client.post(
        "/manage/cardholders/9002", data={"display_name": "Sample Member B"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with engine.read_conn(empty_db) as conn:
        assert repo.label_for(conn, "9002") == "Sample Member B"
