"""SCRUM-216: one selection for the Pulse panel and the correction CLI."""

CANDIDATES = """
SELECT e.id AS file_event_id, e.created_at, e.source,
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
"""


def pending_candidates(cur):
    cur.execute("SELECT to_regclass('public.v_current_event_assessments') AS relation")
    row = cur.fetchone()
    if (row["relation"] if isinstance(row, dict) else row[0]) is None:
        return CANDIDATES
    return CANDIDATES + """
       AND NOT EXISTS (SELECT 1 FROM public.v_current_event_assessments a
                       WHERE a.file_event_id=e.id)"""


def categories(cur):
    cur.execute("SELECT to_regclass('public.v_file_events_categorized')")
    if cur.fetchone()[0] is None:
        return None
    cur.execute("""SELECT event_category, event_type, source, count(*),
                          count(*) FILTER (WHERE is_effective)
                   FROM public.v_file_events_categorized
                   GROUP BY 1,2,3 ORDER BY 1,2,3""")
    return [dict(category=k, event=t, source=s, count=n, effective=active)
            for k, t, s, n, active in cur.fetchall()]


def audit(cur):
    pending = pending_candidates(cur)
    assessments = None
    if pending != CANDIDATES:
        cur.execute("""SELECT classification, reason, count(*), max(assessed_at)
                       FROM public.v_current_event_assessments GROUP BY 1,2 ORDER BY 1,2""")
        assessments = [dict(outcome=k, reason=r, count=n, last=t) for k,r,n,t in cur.fetchall()]
    cur.execute("SELECT rule, source, count(*), max(created_at) FROM (" + pending +
                ") candidates GROUP BY rule, source ORDER BY rule, source")
    candidates = [dict(rule=r, source=s, count=n, last=t) for r, s, n, t in cur.fetchall()]
    cur.execute("""SELECT c.correction_type, e.source, e.event_type, count(*), max(c.created_at)
                   FROM public.file_event_corrections c JOIN public.file_events e ON e.id=c.file_event_id
                   GROUP BY 1,2,3 ORDER BY 5 DESC""")
    applied = [dict(kind=k, source=s, event=e, count=n, last=t) for k,s,e,n,t in cur.fetchall()]
    cur.execute("""SELECT count(*) FILTER (WHERE event_type='MODIFIED'),
                          count(*) FILTER (WHERE event_type='INDEX_METADATA_FILLED')
                   FROM public.v_file_events_effective""")
    modified, maintenance = cur.fetchone()
    cur.execute("""SELECT c.created_at, c.file_event_id, e.file_id, c.correction_type, e.source
                   FROM public.file_event_corrections c JOIN public.file_events e ON e.id=c.file_event_id
                   ORDER BY c.created_at DESC, c.id DESC LIMIT 20""")
    history = [dict(at=t, event_id=i, file_id=f, kind=k, source=s) for t,i,f,k,s in cur.fetchall()]
    return dict(candidates=candidates, applied=applied, modified=modified,
                maintenance=maintenance, history=history, categories=categories(cur),
                assessments=assessments)
