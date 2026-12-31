-- SCRUM-216. Classification describes the observation, not the actor.
CREATE OR REPLACE VIEW public.v_file_events_categorized AS
SELECT e.*,
       CASE
         WHEN e.event_type IN ('INDEX_EXCLUDED','INDEX_METADATA_FILLED','HASH_BACKFILLED','INDEX_REPAIRED')
           OR (e.event_type = 'MODIFIED' AND e.source IN ('hash_backfill','index_reconciliation'))
           THEN 'index_management'
         WHEN e.event_type IN ('CREATED','MODIFIED','OPEN') THEN 'document_activity'
         WHEN e.event_type IN ('MOVED','RENAMED','DELETED','RESTORED','REPLACED') THEN 'file_management'
         WHEN e.event_type IN ('IDENTITY_MATCHED','IDENTITY_REJECTED','IDENTITY_AMBIGUOUS',
                               'HARDLINK_DETECTED','GOLDEN_GROUP_REMOVED','GOLDEN_RECORD_CHANGED',
                               'GOLDEN_RECORD_SELECTED') THEN 'identity_management'
         ELSE 'other'
       END AS event_category,
       effective.id IS NOT NULL AS is_effective
FROM public.file_events e
LEFT JOIN public.v_file_events_effective effective ON effective.id = e.id;
