-- Display-only receipts survive unreconciliation. A reused row ID must not
-- inherit its predecessor's labels or prevent the original's removal.
CREATE TABLE metadata_events (
    id INTEGER PRIMARY KEY,
    incarnation TEXT NOT NULL CHECK(length(incarnation)=32),
    transaction_id INTEGER NOT NULL,
    split_id INTEGER NOT NULL,
    actor TEXT NOT NULL CHECK(actor GLOB 'api:?*'),
    operation_key TEXT NOT NULL UNIQUE,
    request_json TEXT NOT NULL CHECK(json_valid(request_json)),
    result_json TEXT NOT NULL CHECK(json_valid(result_json)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX metadata_by_lifetime ON metadata_events(incarnation,id DESC);
CREATE TRIGGER metadata_no_replace BEFORE INSERT ON metadata_events
WHEN EXISTS(SELECT 1 FROM metadata_events WHERE id=NEW.id OR operation_key=NEW.operation_key)
BEGIN SELECT RAISE(ABORT,'metadata history is immutable'); END;
CREATE TRIGGER metadata_no_update BEFORE UPDATE ON metadata_events
BEGIN SELECT RAISE(ABORT,'metadata history is immutable'); END;
CREATE TRIGGER metadata_no_delete BEFORE DELETE ON metadata_events
BEGIN SELECT RAISE(ABORT,'metadata history is immutable'); END;

-- Check the ledger and evidenced posting dates of both endpoints. An offset
-- can contribute to a different month's grouping from its purchase.
CREATE VIEW v_metadata_periods AS
WITH endpoints(transaction_id,endpoint) AS (
    SELECT id,id FROM transactions
    UNION ALL SELECT source_transaction_id,target_transaction_id FROM transaction_relationships WHERE status='active'
    UNION ALL SELECT target_transaction_id,source_transaction_id FROM transaction_relationships WHERE status='active'
)
SELECT e.transaction_id,substr(t.posted_on,1,7) AS month FROM endpoints e JOIN transactions t ON t.id=e.endpoint
UNION ALL
SELECT e.transaction_id,substr(p.posted_on,1,7) FROM endpoints e JOIN v_posting_sources p ON p.transaction_id=e.endpoint;

CREATE TRIGGER metadata_valid_target BEFORE INSERT ON metadata_events
WHEN NOT EXISTS (
    SELECT 1 FROM activity_subject_incarnations i
    JOIN transaction_splits s ON s.transaction_id=i.transaction_id
    JOIN v_posting_sources p ON p.transaction_id=i.transaction_id
    WHERE i.transaction_id=NEW.transaction_id AND i.incarnation=NEW.incarnation AND s.id=NEW.split_id
          AND p.is_current=1
)
BEGIN SELECT RAISE(ABORT,'invalid metadata target'); END;

CREATE TRIGGER period_policy_guard_metadata_events_insert BEFORE INSERT ON metadata_events
WHEN EXISTS (
    SELECT 1 FROM v_metadata_periods m
    WHERE m.transaction_id=NEW.transaction_id AND m.month IN (
        SELECT month FROM v_period_policy_locked_months
        UNION ALL
        -- As in repo_period_policy, an event supersedes the legacy projection.
        SELECT legacy.month FROM closed_periods legacy
        WHERE legacy.status='closed' AND NOT EXISTS (
            SELECT 1 FROM v_current_period_close_state c WHERE c.month=legacy.month
        )
    )
)
BEGIN SELECT RAISE(ABORT,'period policy rejects write to closed period'); END;
