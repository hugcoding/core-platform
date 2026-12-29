BEGIN;
SET LOCAL lock_timeout = '2s';
LOCK TABLE public.scan_sessions IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT FROM public.scan_sessions WHERE backfill_source IS NOT NULL)
       OR EXISTS (SELECT FROM public.hash_backfill_results) THEN
        RAISE EXCEPTION 'rollback blocked: hash backfill progress history exists';
    END IF;
END $$;
DROP FUNCTION public.advance_hash_backfill(uuid,integer,boolean,integer,text);
DROP TABLE public.hash_backfill_results;
DROP INDEX public.scan_sessions_last_backfill;
ALTER TABLE public.scan_sessions DROP COLUMN backfill_source, DROP COLUMN backfill_enqueued_at,
    DROP COLUMN backfill_error, DROP COLUMN backfill_failed;
COMMIT;
