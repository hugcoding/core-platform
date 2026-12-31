-- SCRUM-218. Run after loading the frozen step-2 IDs into pg_temp.expected_events.
-- Recompute independently, verify every ID and reason before inserting.
CREATE TEMP TABLE verified_events ON COMMIT DROP AS
WITH c AS (
SELECT e.id AS file_event_id,e.file_id,e.new_path,e.scan_session_id,e.content_version,e.signals,f.modified_at_fs,f.content_sha256,f.content_sha256_at,f.updated_at, e.created_at, e.source,
       CASE WHEN e.signals @> '{"sha256_equal":true,"size_changed":false}'::jsonb
                 THEN 'equal_sha256'
            WHEN e.source = 'hash_backfill' THEN 'backfill'
            WHEN e.source = 'filesystem_watcher' THEN 'watcher_delay'
            ELSE 'scanner_delay' END AS rule
FROM public.v_file_events_effective e
LEFT JOIN public.files f ON f.id=e.file_id AND f.path=e.new_path
WHERE e.event_type='MODIFIED' AND e.event_status='active'
  AND e.source IN ('hash_backfill','polling_scanner','filesystem_watcher')
  AND (e.signals @> '{"sha256_equal":true,"size_changed":false}'::jsonb
       OR (NOT (e.signals ? 'sha256_equal')
           AND (e.source='hash_backfill'
                OR e.created_at > to_timestamp(f.modified_at_fs) + interval '5 minutes')))
) , evidence as (
select c.*,case
when rule='backfill' then 'hash_backfill_job'
when rule='scanner_delay' and scan_session_id='4f99ec0c-cd24-4d94-93ac-1fab220f1520' and new_path like '/volume1/backup/NITRO/%' and exists(select from scan_sessions s where s.id=c.scan_session_id and s.type='full' and s.status='finished' and s.jobs_enqueued=2048 and s.jobs_processed=2048) then 'reconciliation_batch'
when file_event_id='56395d4b-31b2-4cdf-b86e-99c226619f01' and file_id=3343453 and exists(
select from v_file_events_effective a join v_file_events_effective b on a.file_id=b.file_id
where a.file_id=c.file_id and a.id='fbc8f71b-6654-478b-99f8-2087f48af116' and b.id='bcc5a6a7-f9af-4d35-a95c-a0ed5eed09ed'
and a.created_at<c.created_at and b.created_at=c.created_at and a.event_type='GOLDEN_RECORD_SELECTED' and b.event_type=a.event_type
and a.signals->>'content_sha256'<>b.signals->>'content_sha256' and a.signals->>'size_bytes'='11339' and b.signals->>'size_bytes'='12246') then 'sha256_and_size_changed'
when rule='scanner_delay' then 'scanner_delay_only'
when rule='watcher_delay' then 'watcher_delay_only'
else 'unverified' end reason from c)
SELECT file_event_id,file_id,source,created_at,scan_session_id,reason,
       CASE WHEN reason IN ('hash_backfill_job','reconciliation_batch') THEN 'probable_administrative'
            WHEN reason='sha256_and_size_changed' THEN 'confirmed_change'
            ELSE 'uncertain' END AS classification
FROM evidence;

DO $$
BEGIN
 IF (SELECT count(*) FROM verified_events) <> 12745 OR EXISTS (
   SELECT 1 FROM verified_events v FULL JOIN pg_temp.expected_events x USING(file_event_id)
   WHERE (v.file_id,v.classification,v.reason) IS DISTINCT FROM (x.file_id,x.classification,x.reason)
 ) THEN RAISE EXCEPTION 'Candidate or evidence drift'; END IF;
END $$;

INSERT INTO public.file_event_assessments (file_event_id,batch_key,classification,reason,evidence)
SELECT file_event_id,'SCRUM-218/v1',classification,reason,
  jsonb_strip_nulls(jsonb_build_object('source',source,'observed_at',created_at,
     'scan_session_id',scan_session_id,'before_event',CASE WHEN classification='confirmed_change'
     THEN 'fbc8f71b-6654-478b-99f8-2087f48af116' END,
     'after_event',CASE WHEN classification='confirmed_change'
     THEN 'bcc5a6a7-f9af-4d35-a95c-a0ed5eed09ed' END))
FROM verified_events
ON CONFLICT (file_event_id,batch_key) DO NOTHING;

DO $$
BEGIN
 IF (SELECT count(*) FROM public.file_event_assessments WHERE batch_key='SCRUM-218/v1') <> 12745
 OR (SELECT count(*) FROM verified_events v JOIN public.file_event_assessments a
 USING(file_event_id,classification,reason) WHERE a.batch_key='SCRUM-218/v1') <> 12745
 THEN RAISE EXCEPTION 'Batch verification failed'; END IF;
END $$;
