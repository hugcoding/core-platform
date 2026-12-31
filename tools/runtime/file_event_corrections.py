#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os

import psycopg2
import psycopg2.extras


CONFIRMATION = "INVALIDATE_NON_MATERIAL_WATCHER_EVENTS"
DUPLICATE_DELETE_CONFIRMATION = "INVALIDATE_DUPLICATE_DELETE_OBSERVATIONS"


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="file-event-corrections")
    result.add_argument(
        "--kind", choices=("read-events", "duplicate-deletes", "maintenance"), default="read-events"
    )
    result.add_argument("--limit", type=int, default=100)
    mode = result.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    result.add_argument("--confirm")
    return result


def connection():
    return psycopg2.connect(
        host=os.getenv("DB_HOST"), port=int(os.getenv("DB_PORT")),
        user=os.getenv("DB_USER"), password=os.getenv("DB_PASS"),
        dbname=os.getenv("DB_NAME"),
    )


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.limit < 1:
        raise SystemExit("--limit must be positive")
    confirmation = {"duplicate-deletes": DUPLICATE_DELETE_CONFIRMATION,
                    "maintenance": "INVALIDATE_VERIFIED_MAINTENANCE",
                    "read-events": CONFIRMATION}[args.kind]
    if args.apply and args.confirm != confirmation:
        raise SystemExit(f"--apply requires --confirm {confirmation}")

    conn = connection()
    conn.autocommit = False
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if args.kind == "duplicate-deletes":
        cur.execute("""
            SELECT scanner.id AS file_event_id, scanner.file_id,
                   scanner.old_path, scanner.created_at,
                   watcher.id AS watcher_event_id,
                   watcher.created_at AS watcher_created_at
            FROM public.v_file_events_effective scanner
            JOIN LATERAL (
                SELECT candidate.id, candidate.created_at
                FROM public.v_file_events_effective candidate
                WHERE candidate.file_id = scanner.file_id
                  AND candidate.event_type = 'DELETED'
                  AND candidate.source = 'filesystem_watcher'
                  AND candidate.old_path = scanner.old_path
                  AND candidate.created_at < scanner.created_at
                ORDER BY candidate.created_at DESC, candidate.id DESC
                LIMIT 1
            ) watcher ON true
            WHERE scanner.event_type = 'DELETED'
              AND scanner.source = 'polling_scanner'
              AND scanner.old_path IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM public.v_file_events_effective intervening
                  WHERE intervening.file_id = scanner.file_id
                    AND intervening.created_at > watcher.created_at
                    AND intervening.created_at < scanner.created_at
                    AND intervening.event_type IN (
                        'RESTORED', 'CREATED', 'MOVED', 'RENAMED'
                    )
              )
            ORDER BY scanner.created_at, scanner.id
            LIMIT %s
        """, (args.limit,))
    else:
        from core.integrity.event_audit import pending_candidates
        scope = " WHERE source='filesystem_watcher'" if args.kind == "read-events" else ""
        cur.execute("SELECT * FROM (" + pending_candidates(cur) + ") candidates" + scope +
                    " ORDER BY (rule='equal_sha256') DESC, created_at, file_event_id LIMIT %s",
                    (args.limit,))
    rows = cur.fetchall()

    inserted = 0
    if args.apply:
        for row in rows:
            if args.kind == "duplicate-deletes":
                correction_type = "duplicate_observation"
                reason = "Polling scanner repeated an effective watcher DELETE without an intervening restore or move"
                evidence = {
                    "scanner_event_created_at": row["created_at"].isoformat(),
                    "watcher_event_id": str(row["watcher_event_id"]),
                    "watcher_event_created_at": row["watcher_created_at"].isoformat(),
                    "file_id": row["file_id"],
                    "old_path": row["old_path"],
                    "rule": "same_file_path_watcher_delete_precedes_scanner_delete_without_intervening_state_change",
                }
            else:
                if row["rule"] != "equal_sha256":
                    continue
                correction_type = "invalidated_as_non_material"
                reason = "Equal SHA-256 and equal size at observation"
                evidence = {"event_created_at": row["created_at"].isoformat(),
                            "source": row["source"], "rule": row["rule"]}
            cur.execute("""
                INSERT INTO public.file_event_corrections (
                    file_event_id, correction_type, reason, evidence
                ) VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (file_event_id, correction_type) DO NOTHING
            """, (
                row["file_event_id"],
                correction_type,
                reason,
                json.dumps(evidence),
            ))
            inserted += cur.rowcount
        conn.commit()
    else:
        conn.rollback()

    print(json.dumps({
        "status": "applied" if args.apply else "dry_run",
        "kind": args.kind,
        "candidates": len(rows),
        "eligible": sum(args.kind == "duplicate-deletes" or row.get("rule") == "equal_sha256"
                        for row in rows),
        "review_only": sum(row.get("rule") in ("watcher_delay", "scanner_delay", "backfill")
                           for row in rows),
        "corrections_inserted": inserted,
        "original_events_deleted": False,
        "file_mutations": False,
    }, sort_keys=True))
    cur.close()
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
