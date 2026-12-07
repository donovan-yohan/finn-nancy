-- Named balance-report selections. Membership preserves the selected account
-- lifetime and label, even after its live account/incarnation rows disappear.
CREATE TABLE account_groups (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    name_key TEXT NOT NULL UNIQUE CHECK (length(name_key) > 0),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (typeof(revision) = 'integer' AND revision > 0)
);

CREATE TRIGGER account_groups_capacity BEFORE INSERT ON account_groups
WHEN (SELECT count(*) FROM account_groups) >= 32
BEGIN
    SELECT RAISE(ABORT, 'account group capacity reached');
END;

CREATE TABLE account_group_members (
    group_id TEXT NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
    -- Intentionally not an FK: deleting an account must leave its selected token
    -- unbound and visible, never cascade away or bind a reused numeric account ID.
    incarnation TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (typeof(position) = 'integer' AND position BETWEEN 1 AND 32),
    saved_name TEXT NOT NULL,
    saved_institution TEXT NOT NULL,
    PRIMARY KEY (group_id, incarnation),
    UNIQUE (group_id, position)
);
