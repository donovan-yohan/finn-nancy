-- Activity review is an overlay, never an accounting or source decision.
-- Row IDs in the predecessor tables can be reused after legitimate deletion.
CREATE TABLE activity_subject_incarnations (
  incarnation TEXT PRIMARY KEY NOT NULL DEFAULT (lower(hex(randomblob(16)))),
  revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
  transaction_id INTEGER UNIQUE REFERENCES transactions(id) ON DELETE CASCADE ON UPDATE CASCADE,
  statement_line_id INTEGER UNIQUE REFERENCES statement_lines(id) ON DELETE CASCADE ON UPDATE CASCADE,
  bank_subject_id INTEGER UNIQUE REFERENCES bank_subjects(id) ON DELETE CASCADE ON UPDATE CASCADE,
  CHECK ((transaction_id IS NOT NULL) + (statement_line_id IS NOT NULL) + (bank_subject_id IS NOT NULL) = 1)
);
INSERT INTO activity_subject_incarnations(transaction_id) SELECT id FROM transactions;
INSERT INTO activity_subject_incarnations(statement_line_id) SELECT id FROM statement_lines;
INSERT INTO activity_subject_incarnations(bank_subject_id) SELECT id FROM bank_subjects;
CREATE TRIGGER activity_bank_subject_incarnation AFTER INSERT ON bank_subjects BEGIN
  INSERT INTO activity_subject_incarnations(bank_subject_id) VALUES (NEW.id);
END;
CREATE TRIGGER activity_transaction_incarnation AFTER INSERT ON transactions BEGIN
  INSERT INTO activity_subject_incarnations(transaction_id) VALUES (NEW.id);
END;
CREATE TRIGGER activity_statement_incarnation AFTER INSERT ON statement_lines BEGIN
  INSERT INTO activity_subject_incarnations(statement_line_id) VALUES (NEW.id);
END;

-- An A → B → A fact edit must not resurrect review authority for A.
CREATE TRIGGER activity_transaction_revision AFTER UPDATE OF account_id, posted_on, description, counterparty,
    amount_cents, flow_kind, source_document_id, source ON transactions
WHEN (OLD.account_id,OLD.posted_on,OLD.description,OLD.counterparty,OLD.amount_cents,OLD.flow_kind,OLD.source_document_id,OLD.source)
  IS NOT (NEW.account_id,NEW.posted_on,NEW.description,NEW.counterparty,NEW.amount_cents,NEW.flow_kind,NEW.source_document_id,NEW.source)
BEGIN
  UPDATE activity_subject_incarnations SET revision=revision+1 WHERE transaction_id=NEW.id;
END;
CREATE TRIGGER activity_statement_revision AFTER UPDATE OF account_id, posted_on, raw_description, amount_cents,
    currency, flow_kind, is_pending, source_document_id, match_status, matched_transaction_id ON statement_lines
WHEN (OLD.account_id,OLD.posted_on,OLD.raw_description,OLD.amount_cents,OLD.currency,OLD.flow_kind,OLD.is_pending,
      OLD.source_document_id,OLD.match_status,OLD.matched_transaction_id)
  IS NOT (NEW.account_id,NEW.posted_on,NEW.raw_description,NEW.amount_cents,NEW.currency,NEW.flow_kind,NEW.is_pending,
          NEW.source_document_id,NEW.match_status,NEW.matched_transaction_id)
BEGIN
  UPDATE activity_subject_incarnations SET revision=revision+1 WHERE statement_line_id=NEW.id;
END;
CREATE TRIGGER activity_account_currency_revision AFTER UPDATE OF currency ON accounts
WHEN OLD.currency<>NEW.currency
BEGIN
  UPDATE activity_subject_incarnations SET revision=revision+1
    WHERE transaction_id IN (SELECT id FROM transactions WHERE account_id=NEW.id)
       OR statement_line_id IN (SELECT id FROM statement_lines WHERE account_id=NEW.id);
END;

CREATE TABLE activity_review_events (
  id INTEGER PRIMARY KEY,
  activity_id TEXT NOT NULL,
  incarnation TEXT NOT NULL CHECK(length(incarnation)=32),
  revision TEXT NOT NULL CHECK(length(revision)=64),
  month TEXT NOT NULL CHECK(month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
  expected_event_id INTEGER NOT NULL CHECK(expected_event_id>=0),
  action TEXT NOT NULL CHECK(action IN ('recognize','unrecognize','flag','unflag','wrong','undo_wrong')),
  recognized INTEGER NOT NULL CHECK(recognized IN (0,1)),
  flagged INTEGER NOT NULL CHECK(flagged IN (0,1)),
  wrong INTEGER NOT NULL CHECK(wrong IN (0,1)),
  actor TEXT NOT NULL,
  operation_key TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX activity_review_by_subject ON activity_review_events(activity_id,revision,id DESC);
CREATE INDEX activity_review_by_month ON activity_review_events(month,id DESC);
CREATE TRIGGER activity_review_no_update BEFORE UPDATE ON activity_review_events BEGIN
  SELECT RAISE(ABORT,'Activity review events are immutable');
END;
CREATE TRIGGER activity_review_no_delete BEFORE DELETE ON activity_review_events BEGIN
  SELECT RAISE(ABORT,'Activity review events are immutable');
END;
CREATE TRIGGER activity_review_compare BEFORE INSERT ON activity_review_events
  WHEN NEW.expected_event_id<>COALESCE((SELECT MAX(id) FROM activity_review_events
       WHERE activity_id=NEW.activity_id AND revision=NEW.revision),0)
BEGIN
  SELECT RAISE(ABORT,'Activity review event changed');
END;
CREATE TRIGGER period_policy_guard_activity_review_events_insert BEFORE INSERT ON activity_review_events
  WHEN EXISTS(SELECT 1 FROM v_period_policy_locked_months WHERE month=NEW.month)
BEGIN
  SELECT RAISE(ABORT,'period policy rejects write to closed period');
END;
