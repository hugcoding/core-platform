"""Emit a psql transaction for the frozen SCRUM-218 batch. No direct DB access."""
import argparse
from collections import Counter
from pathlib import Path
import sqlite3
import sys
import uuid

HERE = Path(__file__).resolve().parent
LABELS = {"Vermoedelijk administratief": "probable_administrative",
          "Bewezen inhoudswijziging": "confirmed_change", "Onzeker": "uncertain"}
COUNTS = {"hash_backfill_job": 8010, "reconciliation_batch": 2048,
          "sha256_and_size_changed": 1, "scanner_delay_only": 2685, "watcher_delay_only": 1}


def snapshot(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = [(str(uuid.UUID(key)), int(fid), LABELS[label], reason)
                for key, fid, label, reason in conn.execute(
                    "SELECT file_event_id,file_id,classification,reason FROM events")]
    finally:
        conn.close()
    if (Counter(r[3] for r in rows) != COUNTS or len({r[0] for r in rows}) != 12745
            or len({r[1] for r in rows}) != 5831):
        raise ValueError("Unexpected SCRUM-218 snapshot")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("register", type=Path)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    rows = snapshot(args.register)
    sql = HERE.joinpath("import_event_assessments.sql").read_text(encoding="utf-8")
    print(r"""\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL statement_timeout='45s';
SET LOCAL lock_timeout='3s';
SET LOCAL jit=off;
CREATE TEMP TABLE baseline ON COMMIT DROP AS
SELECT (SELECT count(*) FROM file_events) AS raw_n,
       (SELECT count(*) FROM v_file_events_effective) AS effective_n,
       (SELECT count(*) FROM file_event_corrections) AS corrections_n;
CREATE TEMP TABLE prior_workset ON COMMIT DROP AS
SELECT file_id,workset_status,last_qualifying_activity_at FROM v_active_document_workset;
CREATE TEMP TABLE expected_events(file_event_id uuid PRIMARY KEY,file_id integer,
 classification text,reason text) ON COMMIT DROP;
COPY expected_events FROM STDIN;""")
    for row in rows:
        print(*row, sep="\t")
    print(r"\.")
    print((HERE.parents[1] / "database/migrations/20261231_event_assessments.sql").read_text(encoding="utf-8"))
    print(sql)
    if not args.commit:
        print(sql.replace("CREATE TEMP TABLE verified_events", "CREATE TEMP TABLE second_pass")
              .replace("FROM verified_events", "FROM second_pass"))
        print("""DO $$ BEGIN
          BEGIN
            DELETE FROM public.file_event_assessments WHERE false;
            RAISE EXCEPTION 'Missing history guard';
          EXCEPTION WHEN raise_exception THEN
            IF SQLERRM NOT LIKE 'Event assessments are append-only%' THEN RAISE; END IF;
          END;
        END $$;""")
    print("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM baseline
            WHERE raw_n=(SELECT count(*) FROM file_events)
              AND effective_n=(SELECT count(*) FROM v_file_events_effective)
              AND corrections_n=(SELECT count(*) FROM file_event_corrections))
        THEN RAISE EXCEPTION 'History mismatch'; END IF;
        IF EXISTS (SELECT 1 FROM prior_workset p FULL JOIN v_active_document_workset w USING(file_id)
                   WHERE (p.workset_status,p.last_qualifying_activity_at) IS DISTINCT FROM
                         (w.workset_status,w.last_qualifying_activity_at)
                   AND coalesce(p.file_id,w.file_id)<>3343453)
        THEN RAISE EXCEPTION 'Unexpected workset drift'; END IF;
        END $$;
        TABLE baseline;
        SELECT classification,count(*),count(*) FILTER(WHERE is_effective),
               count(confirmed_change_observed_at)
        FROM v_assessed_file_events WHERE batch_key='SCRUM-218/v1' GROUP BY 1;
        SELECT count(*) FROM v_active_document_workset;""")
    print("COMMIT;" if args.commit else "ROLLBACK;")


if __name__ == "__main__":
    main()
