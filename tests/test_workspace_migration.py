"""The category/bank additions upgrade a consistent generated legacy copy."""
from pathlib import Path
import shutil
import sqlite3

from app.db import engine, migrate
from app.db import repo_account_groups as groups


def test_category_and_banking_upgrade_preserve_copied_ledger(tmp_path, monkeypatch):
    canonical = migrate.MIGRATIONS_DIR
    legacy_migrations = tmp_path / 'legacy-migrations'
    legacy_migrations.mkdir()
    for path in canonical.glob('*.sql'):
        if path.name < '040_':
            shutil.copy2(path, legacy_migrations / path.name)
    monkeypatch.setattr(migrate, 'MIGRATIONS_DIR', legacy_migrations)
    source = tmp_path / 'generated-legacy.sqlite'
    migrate.seed_sample(source)
    with engine.read_conn(source) as conn:
        expected = {
            table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY id')]
            for table in ('accounts', 'transactions', 'transaction_splits', 'merchant_resolution_events')
        }
        identity = migrate.read_database_identity(conn)
    proof = tmp_path / 'generated-copy.sqlite'
    with sqlite3.connect(source) as source_conn, sqlite3.connect(proof) as proof_conn:
        source_conn.backup(proof_conn)
    monkeypatch.setattr(migrate, 'MIGRATIONS_DIR', canonical)
    assert migrate.init_db(proof) == ['040_category_operations.sql', '041_bank_feed.sql',
                                     '042_household_onboarding.sql', '043_bank_link_checks.sql', '044_rogers_alerts.sql',
                                     '045_activity_views.sql', '046_activity_reference_incarnations.sql', '047_category_targets.sql',
                                     '048_account_groups.sql', '049_bank_observation_private_evidence.sql',
                                     '050_activity_review.sql', '051_goal_revisions.sql', '052_card_roles.sql',
                                     '053_bank_sync_schedules.sql', '054_validated_intake.sql', '055_month_metadata.sql',
                                     '056_metadata_split_identity.sql']
    assert migrate.init_db(proof) == []
    with engine.read_conn(proof) as conn:
        observed = {
            table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY id')]
            for table in expected
        }
        assert observed == expected
        assert migrate.read_database_identity(conn) == identity
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('SELECT COUNT(*) FROM bank_observations').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM bank_associations').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM category_operations').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM rogers_alerts').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM activity_views').fetchone()[0] == 0
        assert groups.list_groups(conn) == ()
    with engine.write_tx(proof) as conn:
        account = groups.list_accounts(conn)[0]
        group_id = groups.create(conn, 'Generated legacy group', [account.key])
    assert migrate.init_db(proof) == []
    with engine.read_conn(proof) as conn:
        group = groups.get_group(conn, group_id)
        assert group is not None and group.members == (account,)
    with engine.read_conn(source) as conn:
        assert conn.execute('SELECT filename FROM schema_migrations ORDER BY filename DESC LIMIT 1').fetchone()[0] == '039_month_spine_budgets.sql'
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='account_groups'").fetchone() is None
