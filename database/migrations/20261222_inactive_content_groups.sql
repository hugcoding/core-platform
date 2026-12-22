-- SCRUM-188: preserve the group's identity and all historical foreign keys.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public.content_groups
    ALTER COLUMN golden_file_id DROP NOT NULL,
    DROP CONSTRAINT content_groups_selection_status_check,
    ADD CONSTRAINT content_groups_selection_status_check CHECK (
        (selection_status = 'inactive' AND golden_file_id IS NULL)
        OR (selection_status IN ('single_source', 'golden_selected', 'golden_selected_tiebreak')
            AND golden_file_id IS NOT NULL)
    );
COMMIT;
