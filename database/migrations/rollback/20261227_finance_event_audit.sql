BEGIN;
SET LOCAL lock_timeout = '2s';
LOCK TABLE finance.finance_import_events, finance.finance_review_events,
 finance.finance_duplicate_events IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS (SELECT FROM finance.finance_import_events)
 OR EXISTS (SELECT FROM finance.finance_review_events)
 OR EXISTS (SELECT FROM finance.finance_duplicate_events) THEN
   RAISE EXCEPTION 'finance_audit_history_present';
 END IF;
END $$;
ALTER TABLE finance.finance_duplicate_events DROP COLUMN sequence_no, DROP COLUMN contract_version;
ALTER TABLE finance.finance_review_events DROP COLUMN contract_version;
ALTER TABLE finance.finance_import_events DROP COLUMN payload_digest, DROP COLUMN contract_version;
DROP FUNCTION finance.import_event_digest(smallint,uuid,text,text,integer,integer,text);
COMMIT;
