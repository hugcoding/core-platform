-- SCRUM-63: only new, explicitly requested hash backfills use this bookkeeping.
BEGIN;
SET LOCAL lock_timeout = '2s';
ALTER TABLE public.scan_sessions
    ADD COLUMN backfill_source text,
    ADD COLUMN backfill_enqueued_at timestamptz,
    ADD COLUMN backfill_error text,
    ADD COLUMN backfill_failed integer NOT NULL DEFAULT 0;
CREATE INDEX scan_sessions_last_backfill ON public.scan_sessions(started_at DESC)
    WHERE type='hash_backfill';

CREATE TABLE public.hash_backfill_results (
    session_id uuid NOT NULL REFERENCES public.scan_sessions(id),
    job_no integer NOT NULL CHECK (job_no > 0),
    failed boolean NOT NULL,
    PRIMARY KEY (session_id, job_no)
);

-- Serialize the producer and consumers on the same row. The last worker may
-- commit before the scanner seals the queue, or vice versa.
CREATE FUNCTION public.advance_hash_backfill(
    sid uuid, job integer DEFAULT NULL, job_failed boolean DEFAULT false,
    queued integer DEFAULT NULL, producer_error text DEFAULT NULL
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE s public.scan_sessions%ROWTYPE;
BEGIN
    SELECT * INTO STRICT s FROM public.scan_sessions
      WHERE id=sid AND type='hash_backfill' AND backfill_source IS NOT NULL FOR UPDATE;
    IF job IS NOT NULL THEN
        IF job > s.files_discovered THEN RAISE EXCEPTION 'invalid_backfill_job'; END IF;
        INSERT INTO public.hash_backfill_results VALUES (sid, job, job_failed)
          ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN RETURN; END IF;
        IF job_failed THEN
            s.backfill_failed := s.backfill_failed + 1;
            s.backfill_error := coalesce(s.backfill_error,'worker_failed');
        ELSE
            s.jobs_processed := s.jobs_processed + 1;
        END IF;
    ELSE
        IF s.backfill_enqueued_at IS NOT NULL OR queued IS NULL OR queued < 0
           OR queued > s.files_discovered
           OR (producer_error IS NULL AND queued <> s.files_discovered) THEN
            RAISE EXCEPTION 'invalid_backfill_enqueue_count';
        END IF;
        s.jobs_enqueued := queued;
        s.backfill_enqueued_at := clock_timestamp();
        s.backfill_error := coalesce(producer_error,s.backfill_error);
    END IF;
    IF s.backfill_enqueued_at IS NOT NULL AND s.status='running' AND
       (producer_error IS NOT NULL OR s.jobs_processed + s.backfill_failed >= s.jobs_enqueued) THEN
        s.status := CASE WHEN s.backfill_error IS NULL AND s.jobs_processed=s.files_discovered
                         THEN 'finished' ELSE 'failed' END;
        s.finished_at := clock_timestamp();
    END IF;
    UPDATE public.scan_sessions SET jobs_processed=s.jobs_processed, jobs_enqueued=s.jobs_enqueued,
        backfill_enqueued_at=s.backfill_enqueued_at, backfill_error=s.backfill_error,
        backfill_failed=s.backfill_failed, status=s.status, finished_at=s.finished_at WHERE id=sid;
END $$;
COMMIT;
