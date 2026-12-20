-- Staging and posting are separate commits. Only new source revisions are admitted.
CREATE INDEX intake_by_predecessor ON bank_observations(connection_id,pending_predecessor)
    WHERE pending_predecessor IS NOT NULL;
CREATE INDEX intake_binding_history ON bank_associations(subject_id);
CREATE INDEX intake_prior_posting ON bank_associations(observation_id);
CREATE INDEX intake_posting_id ON bank_associations(transaction_id);
CREATE INDEX intake_ignored ON bank_exclusions(subject_id,observation_id);
CREATE INDEX intake_candidates ON transactions(account_id,amount_cents,posted_on);
CREATE INDEX intake_dispute ON activity_review_events(incarnation,id DESC);
CREATE TABLE bank_posting_facts (
    observation_id INTEGER PRIMARY KEY REFERENCES bank_observations(id),
    source_code TEXT NOT NULL,
    reference_hash TEXT NOT NULL CHECK(length(reference_hash) IN (0,64)),
    consent_id INTEGER NOT NULL REFERENCES bank_consents(id)
);
CREATE TABLE bank_intake_failures (
    id INTEGER PRIMARY KEY,
    connection_id INTEGER NOT NULL REFERENCES bank_connections(id),
    generation INTEGER NOT NULL,
    reason TEXT NOT NULL,
    provider_account_id TEXT NOT NULL DEFAULT '',
    posted_on TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT '',
    subject_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX bank_intake_generation ON bank_intake_failures(connection_id,generation);

-- A reset increments the line revision. It must not silently reapply a match.
CREATE TABLE statement_intake (
    incarnation TEXT NOT NULL,
    line_revision INTEGER NOT NULL,
    review_revision INTEGER NOT NULL,
    link_id INTEGER NOT NULL,
    PRIMARY KEY(incarnation,line_revision,review_revision)
);

-- Retain decisions across revocation, unreconciliation and row-id reuse.
CREATE TABLE intake_events (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL CHECK(source IN ('bank','statement')),
    incarnation TEXT NOT NULL,
    revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('held','retry','posted','linked','paired')),
    reason TEXT NOT NULL,
    transaction_incarnation TEXT,
    reference_hash TEXT NOT NULL DEFAULT '' CHECK(length(reference_hash) IN (0,64)),
    actor TEXT NOT NULL DEFAULT 'system:intake',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK((state IN ('held','retry')) = (transaction_incarnation IS NULL))
);
CREATE INDEX intake_by_source ON intake_events(incarnation,revision,id DESC);
CREATE INDEX intake_by_reference ON intake_events(reference_hash,transaction_incarnation);
CREATE INDEX intake_by_transaction ON intake_events(transaction_incarnation);

-- Typed components for movements that have no safe legacy flow equivalent.
-- Bind to the booking lifetime, not a reusable SQLite row id.
CREATE TABLE movement_details (
    incarnation TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('debt_payment','debt_draw','interest_charge','withdrawal','investment_transfer')),
    amount_cents INTEGER NOT NULL CHECK(amount_cents <> 0),
    principal_cents INTEGER NOT NULL CHECK(principal_cents >= 0),
    interest_cents INTEGER NOT NULL CHECK(interest_cents >= 0),
    CHECK(CASE kind WHEN 'debt_payment' THEN principal_cents + interest_cents = -amount_cents
          WHEN 'interest_charge' THEN principal_cents = 0 AND interest_cents = -amount_cents
          ELSE principal_cents = 0 AND interest_cents = 0 END),
    CHECK(kind <> 'debt_draw' OR amount_cents > 0),
    CHECK(kind <> 'withdrawal' OR amount_cents < 0)
);
CREATE TRIGGER movement_validate BEFORE INSERT ON movement_details
WHEN NOT EXISTS (SELECT 1 FROM activity_subject_incarnations i JOIN transactions t ON t.id=i.transaction_id
                 WHERE i.incarnation=NEW.incarnation AND t.flow_kind='unknown' AND t.amount_cents=NEW.amount_cents
                 AND t.source IN ('bank_feed','statement')
                 AND NOT EXISTS (SELECT 1 FROM v_period_policy_locked_months WHERE month=substr(t.posted_on,1,7)))
BEGIN SELECT RAISE(ABORT,'invalid or closed movement'); END;
-- SQLite REPLACE can bypass DELETE triggers without recursive_triggers.
CREATE TRIGGER bank_posting_facts_no_replace BEFORE INSERT ON bank_posting_facts
WHEN EXISTS (SELECT 1 FROM bank_posting_facts WHERE observation_id=NEW.observation_id)
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER bank_intake_failures_no_replace BEFORE INSERT ON bank_intake_failures
WHEN EXISTS (SELECT 1 FROM bank_intake_failures WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER intake_events_no_replace BEFORE INSERT ON intake_events
WHEN EXISTS (SELECT 1 FROM intake_events WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER statement_intake_no_replace BEFORE INSERT ON statement_intake
WHEN EXISTS (SELECT 1 FROM statement_intake WHERE rowid=NEW.rowid OR (incarnation=NEW.incarnation AND line_revision=NEW.line_revision AND review_revision=NEW.review_revision))
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER movement_details_no_replace BEFORE INSERT ON movement_details
WHEN EXISTS (SELECT 1 FROM movement_details WHERE rowid=NEW.rowid OR (incarnation=NEW.incarnation))
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER bank_posting_facts_no_update BEFORE UPDATE ON bank_posting_facts
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER bank_posting_facts_no_delete BEFORE DELETE ON bank_posting_facts
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER bank_intake_failures_no_update BEFORE UPDATE ON bank_intake_failures
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER bank_intake_failures_no_delete BEFORE DELETE ON bank_intake_failures
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER statement_intake_no_update BEFORE UPDATE ON statement_intake
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER statement_intake_no_delete BEFORE DELETE ON statement_intake
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER intake_events_no_update BEFORE UPDATE ON intake_events
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER intake_events_no_delete BEFORE DELETE ON intake_events
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER movement_details_no_update BEFORE UPDATE ON movement_details
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;
CREATE TRIGGER movement_details_no_delete BEFORE DELETE ON movement_details
BEGIN SELECT RAISE(ABORT,'intake evidence is immutable'); END;

-- Keep the full original on the line; only the OFX NAME, not an appended
-- MEMO, is a descriptor for posting or matching. Never slice a corrected row.
CREATE VIEW v_intake_lines AS
SELECT l.*, a.statement_review_id AS anchor_review_id, a.source_sha256,
       a.locator_json, a.locator_kind,
       CASE WHEN l.review_revision=1 AND json_extract(a.locator_json,'$.name_chars')>0
            THEN substr(l.raw_description,1,json_extract(a.locator_json,'$.name_chars'))
            ELSE l.raw_description END AS posting_description
FROM statement_lines l LEFT JOIN statement_source_anchors a ON a.id=l.source_anchor_id;

-- One row per accepted piece of posting evidence, never per split. Keep the
-- accepted observation distinct from its replacement during a feed dispute.
CREATE VIEW v_posting_sources AS
SELECT h.transaction_id, 'bank' source, s.id source_id, o.id revision, i.incarnation,
       o.posted_on, o.amount_cents, o.currency, o.description, b.account_id,
       o.connection_id, NULL source_document_id, f.reference_hash, f.source_code,
       NULL card_last4, b.ownership, b.owner_member_id,
       s.observation_id=o.id AND EXISTS (
           SELECT 1 FROM v_bank_bindings n WHERE n.bank_account_id=b.bank_account_id
           AND n.account_id=b.account_id AND n.included=1) AS is_current
FROM v_bank_associations h JOIN bank_subjects s ON s.id=h.subject_id
JOIN bank_observations o ON o.id=h.observation_id JOIN bank_bindings b ON b.id=h.binding_id
JOIN activity_subject_incarnations i ON i.bank_subject_id=s.id
LEFT JOIN bank_posting_facts f ON f.observation_id=o.id
WHERE o.pending=0 AND o.kind<>'removed'
UNION ALL
SELECT l.matched_transaction_id, 'statement', l.id, l.review_revision, i.incarnation,
       l.posted_on, l.amount_cents, l.currency, l.posting_description, l.account_id,
       NULL, l.source_document_id, '', json_extract(l.locator_json,'$.code'),
       json_extract(l.locator_json,'$.card_last4'), NULL, NULL, 1
FROM v_intake_lines l JOIN statement_reviews r ON r.source_document_id=l.source_document_id
JOIN activity_subject_incarnations i ON i.statement_line_id=l.id
JOIN statement_expectation_documents d ON d.source_document_id=l.source_document_id AND d.status='active'
JOIN account_statement_expectations e ON e.id=d.expectation_id
WHERE l.review_disposition='active' AND l.is_pending=0 AND l.match_status IN ('matched','promoted')
AND l.matched_transaction_id IS NOT NULL AND r.review_state IN ('approved','approved_with_override')
AND r.account_id=l.account_id AND r.currency=l.currency AND e.account_id=l.account_id
AND e.lifecycle_state IN ('reviewed','reconciled');
