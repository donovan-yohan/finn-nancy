-- A card link belongs to a category lifetime, not a reusable rowid or label.
CREATE TABLE planning_categories (
    category_id INTEGER PRIMARY KEY REFERENCES categories(id) ON DELETE CASCADE,
    identity TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16))))
);
INSERT INTO planning_categories(category_id) SELECT id FROM categories;
CREATE TRIGGER planning_category_insert AFTER INSERT ON categories BEGIN
    INSERT INTO planning_categories(category_id) VALUES (NEW.id);
END;

-- Deliberately outside budgets, its views, the month spine, and goal funding.
CREATE TABLE category_targets (
    category_key TEXT NOT NULL REFERENCES planning_categories(identity) ON DELETE CASCADE,
    target_month TEXT NOT NULL,
    source_month TEXT NOT NULL CHECK(source_month < target_month),
    amount_cents INTEGER NOT NULL CHECK(typeof(amount_cents)='integer' AND amount_cents >= 0),
    source_observed_cents INTEGER NOT NULL,
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    revision INTEGER NOT NULL CHECK(revision > 0),
    reviewed_token TEXT NOT NULL,
    PRIMARY KEY(category_key, target_month)
);
