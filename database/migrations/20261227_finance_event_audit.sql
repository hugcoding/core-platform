-- SCRUM-152. Preserve every original field, including existing request digests.
BEGIN;
SET LOCAL lock_timeout = '2s';

CREATE FUNCTION finance.import_event_digest(smallint, uuid, text, text, integer, integer, text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
 SELECT encode(sha256(convert_to(json_build_array($1,$2,$3,$4,$5,$6,$7)::text,'UTF8')), 'hex')
$$;

-- Version 1 identifies pre-migration facts. Version 2 applies to new writes.
ALTER TABLE finance.finance_import_events
 ADD COLUMN contract_version smallint NOT NULL DEFAULT 1,
 ADD COLUMN payload_digest text GENERATED ALWAYS AS
   (finance.import_event_digest(contract_version,batch_id,status,reason_code,records,unresolved,actor)) STORED NOT NULL;
ALTER TABLE finance.finance_review_events ADD COLUMN contract_version smallint NOT NULL DEFAULT 1;
-- Existing UUIDs remain the primary keys. Legacy sequence numbers are technical
-- identifiers allocated during migration, not reconstructed decision times.
ALTER TABLE finance.finance_duplicate_events
 ADD COLUMN contract_version smallint NOT NULL DEFAULT 1,
 ADD COLUMN sequence_no bigint GENERATED ALWAYS AS IDENTITY UNIQUE;
GRANT USAGE ON SEQUENCE finance.finance_duplicate_events_sequence_no_seq
 TO core_finance_api,core_finance_ingest;

DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['finance_import_events','finance_review_events','finance_duplicate_events'] LOOP
   EXECUTE format('ALTER TABLE finance.%I ALTER COLUMN contract_version SET DEFAULT 2,
       ADD CONSTRAINT known_contract CHECK (contract_version IN (1,2))', t);
 END LOOP;
END $$;
COMMIT;
