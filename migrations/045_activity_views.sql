-- Household preferences only. No cursor, ledger rows, or ownership claims.
CREATE TABLE activity_views (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE CHECK(length(name) BETWEEN 1 AND 80),
    definition TEXT NOT NULL,
    -- Keep the requested IDs in the definition, but retire their live references
    -- on deletion. Reuse of a SQLite rowid must not resurrect a stale view.
    account_ref INTEGER REFERENCES accounts(id) ON DELETE SET NULL ON UPDATE SET NULL,
    category_ref INTEGER REFERENCES categories(id) ON DELETE SET NULL ON UPDATE SET NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0)
);
