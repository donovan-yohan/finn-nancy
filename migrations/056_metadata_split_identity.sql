-- No backfill. An existing split without a token is still on its 055 lifetime.
-- Insert, replacement or move ends that lifetime, even if the same ID returns.
CREATE TABLE metadata_split_identities (
    split_id INTEGER PRIMARY KEY REFERENCES transaction_splits(id) ON DELETE CASCADE,
    incarnation TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16))))
);

CREATE TRIGGER metadata_split_identity_insert AFTER INSERT ON transaction_splits BEGIN
    INSERT INTO metadata_split_identities(split_id) VALUES (NEW.id);
END;

-- Compare actual keys, including changes through SQLite's rowid aliases.
-- Category corrections do not end the split's lifetime.
CREATE TRIGGER metadata_split_identity_move AFTER UPDATE ON transaction_splits
WHEN OLD.id <> NEW.id OR OLD.transaction_id <> NEW.transaction_id
BEGIN
    DELETE FROM metadata_split_identities WHERE split_id=OLD.id;
    INSERT INTO metadata_split_identities(split_id) VALUES (NEW.id);
END;
