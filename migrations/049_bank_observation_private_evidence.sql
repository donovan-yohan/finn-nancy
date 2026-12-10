-- Private Plaid matching evidence; never joined into general-purpose read surfaces.
CREATE TABLE bank_observation_private_evidence (
 observation_id INTEGER PRIMARY KEY REFERENCES bank_observations(id),
 merchant_entity_id TEXT CHECK(length(merchant_entity_id) BETWEEN 1 AND 256),
 original_description TEXT CHECK(length(original_description) BETWEEN 1 AND 2000),
 counterparties_json TEXT CHECK(CASE WHEN json_valid(counterparties_json)
    THEN json_type(counterparties_json)='array' AND json_array_length(counterparties_json) BETWEEN 1 AND 16
         AND length(counterparties_json)<=24000 ELSE counterparties_json IS NULL END),
 CHECK(merchant_entity_id IS NOT NULL OR original_description IS NOT NULL OR counterparties_json IS NOT NULL)
);
CREATE TRIGGER bank_private_evidence_validate BEFORE INSERT ON bank_observation_private_evidence
 BEGIN
   SELECT RAISE(ABORT,'bank private evidence is immutable')
    WHERE EXISTS (SELECT 1 FROM bank_observation_private_evidence WHERE observation_id=NEW.observation_id);
   SELECT RAISE(ABORT,'invalid bank private evidence observation')
    WHERE NOT EXISTS (SELECT 1 FROM bank_observations WHERE id=NEW.observation_id AND kind IN ('added','modified'));
 END;
CREATE TRIGGER bank_private_evidence_no_update BEFORE UPDATE ON bank_observation_private_evidence
 BEGIN SELECT RAISE(ABORT,'bank private evidence is immutable'); END;
CREATE TRIGGER bank_private_evidence_no_delete BEFORE DELETE ON bank_observation_private_evidence
 BEGIN SELECT RAISE(ABORT,'bank private evidence is immutable'); END;
