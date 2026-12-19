-- No backfill: an existing Item with no preference follows the operator setting.
-- A newly exchanged Item gets an explicit manual preference in the same commit.
CREATE TABLE bank_sync_schedules (
    connection_id INTEGER PRIMARY KEY REFERENCES bank_connections(id),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds BETWEEN 900 AND 86400),
    revision INTEGER NOT NULL CHECK (revision >= 1)
);

-- Latest unsettled attempt only. Successful windows remain the staging record.
CREATE TABLE bank_sync_attempts (
    connection_id INTEGER PRIMARY KEY REFERENCES bank_connections(id),
    outcome TEXT NOT NULL CHECK (outcome IN ('failed', 'not_ready', 'repair')),
    attempted_at INTEGER NOT NULL,
    retry_at INTEGER CHECK (retry_at IS NULL OR retry_at >= attempted_at)
);

-- Link can finish in a worker after the initiating browser session has expired.
-- Never infer authority from the status or the most recent repair of an Item.
CREATE TABLE bank_link_schedule_clients (
    session_id TEXT PRIMARY KEY NOT NULL REFERENCES bank_link_sessions(id),
    client_digest TEXT NOT NULL CHECK (length(client_digest) = 64)
);

-- An operator can replace the editing client for one verified member/connection.
-- Each grant supersedes the previous grant; only the latest can authorize edits.
CREATE TABLE bank_sync_grants (
    connection_id INTEGER NOT NULL REFERENCES bank_connections(id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    member_id INTEGER NOT NULL REFERENCES household_members(id),
    pairing_id TEXT NOT NULL CHECK (length(pairing_id) = 64),
    source TEXT NOT NULL CHECK (source IN ('link', 'operator')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (connection_id, revision)
) WITHOUT ROWID;
