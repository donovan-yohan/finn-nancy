-- Row IDs and labels can both be reused. Give each account/category lifetime
-- a separate opaque identity without changing account, category or ledger rows.
CREATE TABLE activity_reference_incarnations (
    incarnation TEXT PRIMARY KEY NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    account_id INTEGER UNIQUE REFERENCES accounts(id) ON DELETE CASCADE ON UPDATE CASCADE,
    category_id INTEGER UNIQUE REFERENCES categories(id) ON DELETE CASCADE ON UPDATE CASCADE,
    CHECK ((account_id IS NULL) <> (category_id IS NULL))
);
INSERT INTO activity_reference_incarnations(account_id) SELECT id FROM accounts;
INSERT INTO activity_reference_incarnations(category_id) SELECT id FROM categories;
CREATE TRIGGER activity_account_incarnation AFTER INSERT ON accounts BEGIN
    INSERT INTO activity_reference_incarnations(account_id) VALUES (NEW.id);
END;
CREATE TRIGGER activity_category_incarnation AFTER INSERT ON categories BEGIN
    INSERT INTO activity_reference_incarnations(category_id) VALUES (NEW.id);
END;
