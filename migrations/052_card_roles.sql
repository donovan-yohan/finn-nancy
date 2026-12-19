-- Observing or naming a card does not establish its role. Keep existing rows
-- untouched, including household defaults, which have no account to bind.
CREATE UNIQUE INDEX uq_card_holders_id_account ON card_holders(id, account_id);

CREATE TABLE card_roles (
    cardholder_id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('primary', 'supplementary')),
    FOREIGN KEY (cardholder_id, account_id) REFERENCES card_holders(id, account_id)
) WITHOUT ROWID;

CREATE UNIQUE INDEX uq_card_roles_primary ON card_roles(account_id) WHERE role = 'primary';
