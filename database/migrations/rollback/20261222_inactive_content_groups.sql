-- Refuse rollback when it would require discarding history or inventing a golden file.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public.content_groups
    ALTER COLUMN golden_file_id SET NOT NULL,
    DROP CONSTRAINT content_groups_selection_status_check,
    ADD CONSTRAINT content_groups_selection_status_check CHECK (
        selection_status IN ('single_source', 'golden_selected', 'golden_selected_tiebreak')
    );
COMMIT;
