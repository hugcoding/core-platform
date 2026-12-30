-- SCRUM-212. New requests and outcomes are separate, never rewrite review events.
BEGIN;
CREATE TABLE IF NOT EXISTS public.workset_filename_requests (
    id uuid PRIMARY KEY,
    file_id bigint NOT NULL REFERENCES public.files(id),
    action text NOT NULL CHECK (action IN ('save','rename')),
    source_path text NOT NULL,
    content_sha256 text NOT NULL,
    filesystem_device bigint NOT NULL,
    inode bigint NOT NULL,
    requested_name text NOT NULL,
    filename text NOT NULL CHECK (filename NOT IN ('','.','..') AND position('/' in filename)=0),
    reviewer text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS filename_requests_latest
    ON public.workset_filename_requests(file_id,created_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS public.workset_filename_results (
    request_id uuid PRIMARY KEY REFERENCES public.workset_filename_requests(id),
    status text NOT NULL CHECK(status IN ('completed','blocked')),
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE OR REPLACE VIEW public.v_workset_filename_requests AS
SELECT q.*, coalesce(r.status, CASE WHEN q.action='save' THEN 'saved' ELSE 'queued' END) AS status,
       r.reason, r.created_at AS finished_at
FROM public.workset_filename_requests q
LEFT JOIN public.workset_filename_results r ON r.request_id=q.id;
-- Preserve only currently applicable legacy proposals, never enqueue them.
-- Reuse the review ID and timestamp so repeated deploys cannot revive a previous name.
INSERT INTO public.workset_filename_requests
    (id,file_id,action,source_path,content_sha256,filesystem_device,inode,
     requested_name,filename,reviewer,created_at)
SELECT r.id,r.file_id,'save',f.path,f.content_sha256,f.filesystem_device,f.inode,
       coalesce(r.proposed_filename_raw,r.proposed_filename),r.proposed_filename,
       coalesce(r.reviewer,'legacy'),r.created_at
FROM public.v_latest_document_review r
JOIN public.files f ON f.id=r.file_id AND f.deleted_at IS NULL
WHERE r.review_type='target_path' AND r.proposed_filename IS NOT NULL
  AND f.filename<>r.proposed_filename AND f.content_sha256=r.content_sha256
  AND f.filesystem_device IS NOT NULL AND f.inode IS NOT NULL
  AND f.path ~ '^/volume1/data/Persoonlijk/(Actief|Inactief)/'
  AND NOT EXISTS (SELECT 1 FROM public.workset_filename_requests q WHERE q.file_id=f.id)
ON CONFLICT (id) DO NOTHING;

-- Same-folder renames also supersede a previous managed location.


CREATE OR REPLACE VIEW public.v_workset_current_physical_location AS
SELECT DISTINCT ON (status.file_id)
       status.file_id,
       status.plan_id,
       status.id AS plan_item_id,
       status.source_path AS registered_source_path,
       COALESCE(latest_move.new_path, status.target_path) AS current_path,
       status.effective_lifecycle,
       item.deletion_nomination_id,
       status.current_status,
       GREATEST(status.status_changed_at, latest_move.created_at) AS status_changed_at,
       CASE
           WHEN status.effective_lifecycle = 'deletion_review'
             OR latest_move.new_path LIKE '/volume1/data/.core/quarantaine/verwijderreview/%'
               THEN 'deletion_quarantine'
           WHEN COALESCE(latest_move.new_path, status.target_path) LIKE '/volume1/data/Persoonlijk/Inactief/%'
               THEN 'personal_inactive'
           WHEN COALESCE(latest_move.new_path, status.target_path) LIKE '/volume1/data/Persoonlijk/Actief/%'
               THEN 'personal_active'
           WHEN status.effective_lifecycle = 'archive' THEN 'personal_inactive'
           ELSE 'personal_active'
       END AS location_kind
FROM public.v_personal_migration_item_status status
JOIN public.personal_migration_plan_items item ON item.id = status.id
LEFT JOIN LATERAL (
    SELECT event.new_path, event.created_at
    FROM public.file_events event
    WHERE event.file_id = status.file_id
      AND event.event_type IN ('MOVED','RENAMED')
      AND event.created_at > status.status_changed_at
      AND event.new_path LIKE '/volume1/data/%'
    ORDER BY event.created_at DESC, event.id DESC
    LIMIT 1
) latest_move ON true
WHERE status.current_status IN ('verified', 'event_correlated')
ORDER BY status.file_id, status.status_changed_at DESC, status.id DESC;

COMMENT ON VIEW public.v_workset_current_physical_location IS
    'Current verified CORE-managed path; a newer correlated MOVED or RENAMED event supersedes a stale migration-plan target.';

COMMIT;
