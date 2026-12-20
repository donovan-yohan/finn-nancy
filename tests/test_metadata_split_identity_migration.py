"""Split lifetimes for monthly labels, including a populated 055 backup."""
import re
import shutil
import sqlite3
from contextlib import closing

import pytest

from app.db import engine, migrate, repo_statement_expectations as expectations
from app.reporting import enrichment


def _identities(conn):
    rows = conn.execute('SELECT split_id, incarnation FROM metadata_split_identities').fetchall()
    assert {row[0] for row in rows} <= {row[0] for row in conn.execute('SELECT id FROM transaction_splits')}
    assert len({row[1] for row in rows}) == len(rows)
    assert all(re.fullmatch('[0-9a-f]{32}', row[1]) for row in rows)
    return dict(rows)


def _seed_055_event(conn):
    # Keep the split ID distinct from the transaction ID. Use the real 055 target guard.
    conn.execute('UPDATE transaction_splits SET id=103 WHERE transaction_id=3')
    doc = conn.execute("""INSERT INTO source_documents(kind, storage_ref, status)
                          VALUES ('statement', 'generated/january', 'processed')""").lastrowid
    conn.execute("""INSERT INTO statement_reviews(source_document_id, account_id, period_month,
                        currency, activity_kind, review_state, reviewed_at, reviewed_by)
                    VALUES (?, 3, '2026-01', 'CAD', 'transactions', 'approved', CURRENT_TIMESTAMP, 'fixture')""",
                 (doc,))
    conn.execute("""INSERT INTO statement_lines(source_document_id, account_id, posted_on, raw_description,
                        amount_cents, statement_period, row_hash, match_status, matched_transaction_id, flow_kind)
                    SELECT ?, account_id, posted_on, description, amount_cents, '2026-01', 'generated-sale',
                           'matched', id, flow_kind FROM transactions WHERE id=3""", (doc,))
    expectations.attach_exact_document(conn, doc, actor='fixture', reason='Generated statement')
    expectations.mark_document_reviewed(conn, doc, actor='fixture', reason='Generated review')
    conn.execute("""INSERT INTO metadata_events(incarnation, transaction_id, split_id, actor,
                        operation_key, request_json, result_json)
                    SELECT incarnation, transaction_id, 103, 'api:fixture', 'legacy-label',
                           '{"action": "set", "expected_revision": "' || lower(hex(zeroblob(32))) ||
                           '", "merchant": "Generated Market"}',
                           '{"after":{"merchant":"Generated Market"},"evidence":{"claims":[]}}'
                    FROM activity_subject_incarnations WHERE transaction_id=3""")


def _originals(conn):
    return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1').fetchall() for table in (
        'transactions', 'transaction_splits', 'source_documents', 'statement_lines',
        'activity_subject_incarnations', 'metadata_events',
    )}


@pytest.fixture
def upgraded_055(tmp_path, monkeypatch):
    source, proof = tmp_path / 'before.sqlite', tmp_path / 'copy.sqlite'
    old = tmp_path / 'migrations'
    old.mkdir()
    for migration in migrate.MIGRATIONS_DIR.glob('*.sql'):
        if migration.name <= '055_month_metadata.sql':
            shutil.copy2(migration, old / migration.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrate, 'MIGRATIONS_DIR', old)
        migrate.seed_sample(source)
    with engine.write_tx(source) as conn:
        assert conn.execute('SELECT max(filename) FROM schema_migrations').fetchone()[0] == '055_month_metadata.sql'
        _seed_055_event(conn)
    with engine.read_conn(source) as conn, closing(sqlite3.connect(proof)) as copy:
        conn.backup(copy)
        expected = _originals(conn)
        assert len(expected['metadata_events']) == 1
        identity = migrate.read_database_identity(conn)
        assert identity is not None
    assert migrate.init_db(proof) == ['056_metadata_split_identity.sql']
    return proof, expected, identity


def test_upgrade_055_copy_preserves_label_history_and_existing_splits(upgraded_055):
    proof, expected, identity = upgraded_055
    with engine.read_conn(proof) as conn:
        initial = _identities(conn)
        assert expected['transaction_splits'] and initial == {}
    assert migrate.init_db(proof) == []
    with engine.read_conn(proof) as conn:
        assert _identities(conn) == initial
        assert _originals(conn) == expected
        assert migrate.read_database_identity(conn) == identity
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_legacy_retry_is_scoped_to_the_original_transaction_lifetime(upgraded_055):
    proof, expected, _ = upgraded_055
    with engine.write_tx(proof) as conn:
        def retry():
            return enrichment.record(conn, 3, 'CAD', actor='api:fixture', operation_key='legacy-label',
                                     split_id=103, action='set', expected_revision='0' * 64, merchant='Generated Market')

        assert retry()['id'] == expected['metadata_events'][0]['id']
        # The two numeric IDs could already have been reused before migration 056.
        conn.execute('''UPDATE activity_subject_incarnations SET incarnation=lower(hex(randomblob(16)))
                        WHERE transaction_id=3''')
        with pytest.raises(enrichment.Conflict):
            retry()
        assert conn.execute('SELECT * FROM metadata_events').fetchall() == expected['metadata_events']


def test_fresh_splits_get_unique_nonlegacy_identities(sample_db):
    with engine.write_tx(sample_db) as conn:
        initial = _identities(conn)
        assert initial.keys() == {row[0] for row in conn.execute('SELECT id FROM transaction_splits')}
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            conn.execute('UPDATE metadata_split_identities SET incarnation=? WHERE split_id=4', (initial[3],))
    assert migrate.init_db(sample_db) == []
    with engine.read_conn(sample_db) as conn:
        assert _identities(conn) == initial


@pytest.mark.parametrize('replace', [False, True], ids=['delete-recreate', 'insert-or-replace'])
def test_reused_split_id_does_not_inherit_legacy_label(upgraded_055, replace):
    proof, expected, _ = upgraded_055
    with engine.write_tx(proof) as conn:
        before = _identities(conn)
        split = conn.execute('SELECT * FROM transaction_splits WHERE id=103').fetchone()
        if replace:
            conn.execute('INSERT OR REPLACE INTO transaction_splits VALUES (?,?,?,?,?)', split)
        else:
            conn.execute('DELETE FROM transaction_splits WHERE id=103')
            assert 103 not in _identities(conn)
            conn.execute('INSERT INTO transaction_splits VALUES (?,?,?,?,?)', split)
        after = _identities(conn)
        assert 103 not in before and after.keys() == {103}
        conn.execute('INSERT OR REPLACE INTO transaction_splits VALUES (?,?,?,?,?)', split)
        assert _identities(conn)[103] != after[103]
        assert _originals(conn) == expected


@pytest.mark.parametrize(('column', 'original', 'other', 'moved_id'), [
    ('id', 103, 203, 203),
    ('rowid', 103, 203, 203),
    ('transaction_id', 3, 4, 103),
])
def test_moving_a_split_back_never_restores_its_identity(upgraded_055, column, original, other, moved_id):
    proof, expected, _ = upgraded_055
    with engine.write_tx(proof) as conn:
        before = _identities(conn)
        conn.execute(f'UPDATE transaction_splits SET {column}=? WHERE id=103', (other,))
        moved = _identities(conn)[moved_id]
        assert 103 not in before
        conn.execute(f'UPDATE transaction_splits SET {column}=? WHERE id=?', (original, moved_id))
        after = _identities(conn)
        assert after.keys() == {103} and after[103] != moved
        assert _originals(conn) == expected
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_category_edit_keeps_the_merchant_target(upgraded_055):
    proof, expected, _ = upgraded_055
    with engine.write_tx(proof) as conn:
        before = _identities(conn)
        changed = conn.execute('UPDATE transaction_splits SET category_id=5 WHERE id=103 AND category_id=4')
        assert changed.rowcount == 1
        assert _identities(conn) == before
        conn.execute('UPDATE transaction_splits SET id=id, transaction_id=transaction_id WHERE id=103')
        assert _identities(conn) == before
        assert conn.execute('SELECT * FROM metadata_events').fetchall() == expected['metadata_events']
