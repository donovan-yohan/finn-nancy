-- An old form must stay stale after pause/reactivate, a funding correction,
-- or deletion followed by reuse of the same integer goal ID.
CREATE TABLE goal_revisions (
    goal_id INTEGER PRIMARY KEY REFERENCES goals(id) ON DELETE CASCADE ON UPDATE CASCADE,
    revision TEXT NOT NULL DEFAULT (lower(hex(randomblob(16))))
);
INSERT INTO goal_revisions(goal_id) SELECT id FROM goals;

CREATE TRIGGER goal_revision_insert AFTER INSERT ON goals BEGIN
    INSERT INTO goal_revisions(goal_id) VALUES (NEW.id);
END;
CREATE TRIGGER goal_revision_update AFTER UPDATE ON goals BEGIN
    UPDATE goal_revisions SET revision=lower(hex(randomblob(16))) WHERE goal_id=NEW.id;
END;
CREATE TRIGGER goal_funding_revision_insert AFTER INSERT ON goal_ledger BEGIN
    UPDATE goal_revisions SET revision=lower(hex(randomblob(16))) WHERE goal_id=NEW.goal_id;
END;
CREATE TRIGGER goal_funding_revision_update AFTER UPDATE ON goal_ledger BEGIN
    UPDATE goal_revisions SET revision=lower(hex(randomblob(16))) WHERE goal_id IN (OLD.goal_id, NEW.goal_id);
END;
CREATE TRIGGER goal_funding_revision_delete AFTER DELETE ON goal_ledger BEGIN
    UPDATE goal_revisions SET revision=lower(hex(randomblob(16))) WHERE goal_id=OLD.goal_id;
END;
