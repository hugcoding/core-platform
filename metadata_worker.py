#!/usr/bin/env python3
import os
import json
import hashlib
import socket
import logging
from datetime import datetime, timezone

import redis
import psycopg2
import psycopg2.extras
import magic
import pyvips
import xxhash

from core.integrity.golden_record import (
    ALGORITHM_VERSION, comparison_confidence, rank_candidates, selection_metadata,
)
from core.metadata.date_evidence import (
    SUPPORTED_EXTENSIONS as DATE_EVIDENCE_EXTENSIONS,
    extract_date_evidence,
    idempotency_key as date_evidence_idempotency_key,
)
from pathlib import Path

from core.organization.privacy_classification import (
    RULE_VERSION as PRIVACY_RULE_VERSION,
    propose_privacy,
)
from core.semantic.extraction import (
    EXTRACTOR_VERSION,
    extract_document,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("metadata-worker")

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))

STREAM_KEY = "scan_stream"
REALTIME_STREAM_KEY = os.getenv("REALTIME_STREAM_KEY", "scan_stream_realtime")
GROUP_NAME = "metadata_group"
DLQ_STREAM = "scan_stream_dlq"

LOCK_KEY = "metadata_worker:lock"
LOCK_TTL = 90

HEARTBEAT_KEY = "metadata_worker:heartbeat"
HEARTBEAT_STATUS_KEY = "metadata_worker:heartbeat:status"
LAST_EVENT_KEY = "metadata_worker:last_event"
HEARTBEAT_TTL = 120

CONSUMER_NAME = socket.gethostname()
FORCE_FULL = os.getenv("FORCE_FULL_METADATA", "false").lower() == "true"
FULL_HASH_EXTENSIONS = {
    "doc", "docx", "odt", "rtf", "txt", "md", "pdf",
    "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp",
}

r = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    decode_responses=True,
    socket_timeout=30,
    socket_connect_timeout=10,
    retry_on_timeout=True,
)

_db_conn = None


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def heartbeat(status="running"):
    try:
        r.set(HEARTBEAT_KEY, utc_now(), ex=HEARTBEAT_TTL)
        r.set(HEARTBEAT_STATUS_KEY, status, ex=HEARTBEAT_TTL)
    except Exception as e:
        logger.warning("Heartbeat failed: %s", e)


def get_db():
    global _db_conn
    if _db_conn is None or _db_conn.closed:
        _db_conn = psycopg2.connect(
            host=os.getenv("DB_HOST"),
            port=int(os.getenv("DB_PORT")),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASS"),
            dbname=os.getenv("DB_NAME"),
        )
        _db_conn.autocommit = False
        logger.info("Database connected")
    return _db_conn


def acquire_lock():
    owner = r.get(LOCK_KEY)
    if owner and owner != CONSUMER_NAME:
        owner_hb = r.get(HEARTBEAT_KEY)
        if owner_hb:
            logger.warning("Metadata worker already running: owner=%s heartbeat=%s", owner, owner_hb)
            return False
        logger.warning("Stale metadata worker lock found: owner=%s, taking over", owner)
        r.delete(LOCK_KEY)

    ok = r.set(LOCK_KEY, CONSUMER_NAME, nx=True, ex=LOCK_TTL)
    if not ok:
        logger.warning("Metadata worker lock busy: %s", r.get(LOCK_KEY))
        return False

    logger.info("Metadata worker lock acquired by %s", CONSUMER_NAME)
    return True


def refresh_lock():
    try:
        if r.get(LOCK_KEY) == CONSUMER_NAME:
            r.expire(LOCK_KEY, LOCK_TTL)
    except Exception as e:
        logger.warning("Lock refresh failed: %s", e)


def release_lock():
    try:
        if r.get(LOCK_KEY) == CONSUMER_NAME:
            r.delete(LOCK_KEY)
    except Exception:
        pass


def ensure_group(stream_key=STREAM_KEY):
    try:
        r.xgroup_create(stream_key, GROUP_NAME, id="0", mkstream=True)
        logger.info("Redis consumer group created")
    except redis.exceptions.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise


def read_next_batch():
    realtime = r.xreadgroup(
        GROUP_NAME,
        CONSUMER_NAME,
        streams={REALTIME_STREAM_KEY: ">"},
        count=50,
    )
    if realtime:
        return realtime
    return r.xreadgroup(
        GROUP_NAME,
        CONSUMER_NAME,
        streams={STREAM_KEY: ">"},
        count=10,
        block=1000,
    )


def upsert_folder(cur, path):
    path = os.path.normpath(path)
    if not path or path == "/":
        return None

    cur.execute("SELECT id FROM folders WHERE path = %s", (path,))
    row = cur.fetchone()
    if row:
        return row["id"]

    parent = os.path.dirname(path)
    parent_id = None if parent == path else upsert_folder(cur, parent)

    cur.execute("""
        INSERT INTO folders (path, parent_id)
        VALUES (%s, %s)
        ON CONFLICT (path) DO UPDATE SET
            path = EXCLUDED.path
        RETURNING id
    """, (path, parent_id))

    return cur.fetchone()["id"]


def hash_first_1024(path):
    try:
        with open(path, "rb") as f:
            return xxhash.xxh64(f.read(1024)).hexdigest()
    except Exception:
        return None


def hash_full_sha256(path, chunk_size=1024 * 1024):
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    return digest.hexdigest()
                digest.update(chunk)
    except Exception as exc:
        logger.warning("Full SHA-256 failed: %s err=%s", path, exc)
        return None


def get_mime(path):
    try:
        return magic.from_file(path, mime=True)
    except Exception as e:
        logger.warning("MIME failed: %s err=%s", path, e)
        return None


def get_image_dims(path, mime):
    if not mime or not mime.startswith("image/"):
        return None, None

    try:
        img = pyvips.Image.new_from_file(path)
        return img.width, img.height
    except Exception as e:
        logger.warning("Image metadata failed: %s err=%s", path, e)
        return None, None


def path_is_missing(path):
    try:
        os.stat(path)
        return False
    except FileNotFoundError:
        return True
    except OSError:
        return False


def get_file_by_path(cur, path):
    cur.execute(
        """SELECT id, path, deleted_at, size_bytes, modified_at_fs,
                  filesystem_device, inode, content_sha256, hash_content, created_at, updated_at
           FROM files WHERE path = %s""",
        (path,),
    )
    return cur.fetchone()


def recompute_golden_group(cur, content_sha256, size_bytes, source):
    if not content_sha256 or size_bytes is None:
        return
    if size_bytes <= 0:
        # Empty files remain inventoried; the migration audits legacy cleanup.
        return
    # Serialize changes to an existing group before reading its active members.
    cur.execute(
        """SELECT id, golden_file_id
           FROM content_groups
           WHERE content_sha256 = %s AND size_bytes = %s FOR UPDATE""",
        (content_sha256, size_bytes),
    )
    existing = cur.fetchone()
    cur.execute(
        """SELECT id AS file_id, path, size_bytes, created_at, updated_at
           FROM files
           WHERE content_sha256 = %s
             AND size_bytes = %s
             AND size_bytes > 0
             AND deleted_at IS NULL
           ORDER BY id""",
        (content_sha256, size_bytes),
    )
    candidates = cur.fetchall()
    if not candidates:
        if existing and existing["golden_file_id"] is not None:
            # Reviews and lifecycle events refer to this stable identity.
            cur.execute(
                """UPDATE content_groups
                   SET golden_file_id = NULL, selection_status = 'inactive', updated_at = NOW()
                   WHERE id = %s""",
                (existing["id"],),
            )
            cur.execute("DELETE FROM content_group_members WHERE content_group_id = %s", (existing["id"],))
            insert_file_event(
                cur,
                file_id=existing["golden_file_id"],
                event_type="GOLDEN_GROUP_REMOVED",
                source=source,
                decision="no_active_members",
                signals={"content_sha256": content_sha256, "size_bytes": size_bytes},
            )
        return

    ranked = rank_candidates(candidates)
    confidence, status, margin = selection_metadata(ranked)
    golden = ranked[0]
    cur.execute("SET CONSTRAINTS content_groups_golden_member_fk DEFERRED")
    if existing:
        group_id = existing["id"]
        cur.execute(
            """UPDATE content_groups SET
                   golden_file_id = %s,
                   golden_score = %s,
                   confidence = %s,
                   selection_status = %s,
                   algorithm_version = %s,
                   selected_at = NOW(),
                   updated_at = NOW()
               WHERE id = %s""",
            (
                golden["file_id"], golden["selection_score"], confidence,
                status, ALGORITHM_VERSION, group_id,
            ),
        )
        cur.execute("DELETE FROM content_group_members WHERE content_group_id = %s", (group_id,))
    else:
        cur.execute(
            """INSERT INTO content_groups (
                   content_sha256, size_bytes, golden_file_id, golden_score,
                   confidence, selection_status, algorithm_version
               ) VALUES (%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (
                content_sha256, size_bytes, golden["file_id"],
                golden["selection_score"], confidence, status, ALGORITHM_VERSION,
            ),
        )
        group_id = cur.fetchone()["id"]

    for candidate in ranked:
        cur.execute(
            """INSERT INTO content_group_members (
                   content_group_id, file_id, source_path_snapshot,
                   selection_score, selection_rank, selection_reasons
               ) VALUES (%s,%s,%s,%s,%s,%s::jsonb)""",
            (
                group_id, candidate["file_id"], candidate["path"],
                candidate["selection_score"], candidate["selection_rank"],
                json.dumps(candidate["selection_reasons"]),
            ),
        )

    old_golden = existing["golden_file_id"] if existing else None
    if old_golden != golden["file_id"]:
        insert_file_event(
            cur,
            file_id=golden["file_id"],
            candidate_file_id=old_golden,
            event_type="GOLDEN_RECORD_CHANGED" if old_golden is not None else "GOLDEN_RECORD_SELECTED",
            source=source,
            score=golden["selection_score"],
            level=confidence,
            decision=status,
            signals={
                "content_sha256": content_sha256,
                "size_bytes": size_bytes,
                "member_count": len(ranked),
                "score_margin": margin,
                "algorithm_version": ALGORITHM_VERSION,
                "exact_match_basis": golden["exact_match_basis"],
                "content_integrity_status": golden["content_integrity_status"],
                "selection_quality_scope": golden["selection_quality_scope"],
                "provenance_quality_score": golden["provenance_quality_score"],
                "golden_comparison_confidence": comparison_confidence(confidence, status),
            },
        )


def classify_path_mutation(existing_file):
    if not existing_file:
        return "CREATED"
    if existing_file["deleted_at"] is not None:
        return "RESTORED"
    return "MODIFIED"


def observed_file_state_is_unchanged(
    existing_file, *, size_bytes, modified_at_fs, filesystem_device, inode
):
    """Return true when an UPSERT contains no material filesystem change.

    Watchers may emit notifications when a file is merely opened and closed.  Those
    notifications must not become document mutations or refresh workset activity.
    """
    if not existing_file or existing_file.get("deleted_at") is not None:
        return False
    return (
        existing_file.get("size_bytes") == size_bytes
        and existing_file.get("modified_at_fs") == modified_at_fs
        and existing_file.get("filesystem_device") == filesystem_device
        and existing_file.get("inode") == inode
    )


def classify_rename_mutation(old_path, new_path):
    if os.path.dirname(old_path) == os.path.dirname(new_path):
        return "RENAMED"
    return "MOVED"


def identity_confidence(candidate, filesystem_device, inode, size_bytes, modified_at_fs, content_hash):
    signals = {
        "filesystem_device_match": candidate.get("filesystem_device") == filesystem_device,
        "inode_match": candidate.get("inode") == inode,
        "size_match": candidate.get("size_bytes") == size_bytes,
        "mtime_match": candidate.get("modified_at_fs") == modified_at_fs,
        "content_hash_match": bool(content_hash) and candidate.get("hash_content") == content_hash,
        "old_path_missing": path_is_missing(candidate["path"]),
    }
    weights = {
        "filesystem_device_match": 20,
        "inode_match": 20,
        "size_match": 10,
        "mtime_match": 10,
        "content_hash_match": 30,
        "old_path_missing": 10,
    }
    score = sum(weights[name] for name, matched in signals.items() if matched)
    level = "high" if score >= 90 else "medium" if score >= 65 else "low"
    return score, level, signals


def insert_file_event(cur, *, file_id, event_type, source, old_path=None,
                      new_path=None, candidate_file_id=None, score=None,
                      level=None, decision=None, signals=None, reason=None,
                      scan_session_id=None):
    scan_session_id = scan_session_id or None
    cur.execute("""
        INSERT INTO file_events (
            file_id, candidate_file_id, event_type, old_path, new_path,
            confidence_score, confidence_level, decision, signals, reason,
            scan_session_id, source
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)
    """, (
        file_id, candidate_file_id, event_type, old_path, new_path,
        score, level, decision, json.dumps(signals or {}), reason,
        scan_session_id, source,
    ))


def evaluate_identity_match(cur, path, filesystem_device, inode, size_bytes, modified_at_fs, content_hash):
    cur.execute("""
        SELECT id, path, filesystem_device, inode, size_bytes, modified_at_fs,
               hash_content, content_sha256, created_at, updated_at
        FROM files
        WHERE filesystem_device = %s
          AND inode = %s
          AND path <> %s
          AND deleted_at IS NULL
        ORDER BY id
    """, (filesystem_device, inode, path))

    rows = cur.fetchall()
    existing_paths = [row for row in rows if not path_is_missing(row["path"])]
    missing_candidates = [row for row in rows if row not in existing_paths]

    if existing_paths:
        return {
            "candidate": existing_paths[0],
            "event_type": "HARDLINK_DETECTED",
            "level": "ambiguous",
            "score": None,
            "signals": {"candidate_count": len(rows), "old_path_missing": False},
            "decision": "created_separate",
            "reason": "same inode is still active at another path",
        }

    if len(missing_candidates) != 1:
        return {
            "candidate": missing_candidates[0] if missing_candidates else None,
            "event_type": "IDENTITY_AMBIGUOUS" if missing_candidates else None,
            "level": "ambiguous" if missing_candidates else None,
            "score": None,
            "signals": {"candidate_count": len(missing_candidates)},
            "decision": "created_separate",
            "reason": "multiple missing candidates" if missing_candidates else "no candidate",
        }

    candidate = missing_candidates[0]
    score, level, signals = identity_confidence(
        candidate, filesystem_device, inode, size_bytes, modified_at_fs, content_hash
    )
    signals["candidate_count"] = 1
    matched = level == "high"
    return {
        "candidate": candidate,
        "event_type": "IDENTITY_MATCHED" if matched else "IDENTITY_REJECTED",
        "level": level,
        "score": score,
        "signals": signals,
        "decision": "auto_linked" if matched else "created_separate",
        "reason": "unique high-confidence match" if matched else "confidence below automatic threshold",
    }


def find_rename_candidate(cur, path, inode, size_bytes, modified_at_fs,
                          content_hash=None, filesystem_device=None):
    result = evaluate_identity_match(
        cur, path, filesystem_device, inode, size_bytes, modified_at_fs, content_hash
    )
    return result["candidate"] if result["decision"] == "auto_linked" else None


def persist_date_evidence(cur, *, file_id, path, extension, content_sha256, size_bytes,
                          strict_extraction=False):
    """Append embedded temporal observations without making them authoritative."""
    if extension not in DATE_EVIDENCE_EXTENSIONS or not content_sha256 or size_bytes <= 0:
        return 0
    cur.execute("SELECT to_regclass('public.file_date_evidence') AS relation", ())
    relation = cur.fetchone()
    if not relation or not relation.get("relation"):
        logger.warning("Date evidence schema unavailable; skipping: %s", path)
        return 0
    try:
        observations = extract_date_evidence(path, extension=extension)
    except Exception as exc:
        if strict_extraction:
            raise
        logger.warning("Date evidence extraction skipped for %s: %s", path, exc)
        return 0

    cur.execute("""
        SELECT id
        FROM content_groups
        WHERE content_sha256 = %s AND size_bytes = %s
    """, (content_sha256, size_bytes))
    group = cur.fetchone()
    content_group_id = group["id"] if group else None
    inserted = 0
    for observation in observations:
        key = date_evidence_idempotency_key(file_id, content_sha256, observation)
        cur.execute("""
            INSERT INTO file_date_evidence (
                file_id, content_group_id, content_sha256, evidence_scope, date_type,
                source_type, source_field, value_at, local_value,
                timezone_offset_minutes, timezone_status, raw_value,
                confidence, extractor_version, idempotency_key, details
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
            ON CONFLICT (idempotency_key) DO NOTHING
        """, (
            file_id, content_group_id, content_sha256, observation["evidence_scope"],
            observation["date_type"],
            observation["source_type"], observation["source_field"],
            observation["value_at"], observation["local_value"],
            observation["timezone_offset_minutes"], observation["timezone_status"],
            observation["raw_value"], observation["confidence"],
            observation["extractor_version"], key,
            json.dumps(observation["details"], sort_keys=True),
        ))
        rowcount = getattr(cur, "rowcount", 0)
        inserted += rowcount if rowcount and rowcount > 0 else 0
    return inserted

def persist_privacy_evidence(
    cur,
    *,
    file_id,
    path,
    extension,
    content_sha256,
    size_bytes,
):
    """Persist deterministic privacy signals without storing sensitive values."""
    if extension not in {"pdf", "docx"}:
        return

    if not content_sha256 or size_bytes <= 0:
        return

    cur.execute("""
        SELECT 1
        FROM public.file_privacy_evidence
        WHERE file_id = %s
          AND content_sha256 = %s
          AND rule_version = %s
        LIMIT 1
    """, (
        file_id,
        content_sha256,
        PRIVACY_RULE_VERSION,
    ))

    if cur.fetchone():
        return

    try:
        text, _pages = extract_document(Path(path))
    except Exception as exc:
        logger.warning(
            "Privacy extraction skipped for %s: %s",
            path,
            exc,
        )
        return

    normalized = " ".join(str(text or "").split())

    if not normalized:
        return

    proposal = propose_privacy({
        "filename": os.path.basename(path),
        "path": path,
        "extracted_text": normalized,
    })

    cur.execute("""
        INSERT INTO public.file_privacy_evidence (
            file_id,
            content_sha256,
            classification,
            confidence,
            signals,
            rule_version,
            extractor_version
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (
            file_id,
            content_sha256,
            rule_version
        ) DO NOTHING
    """, (
        file_id,
        content_sha256,
        proposal["classification"],
        proposal["confidence"],
        proposal["evidence"],
        proposal["rule_version"],
        EXTRACTOR_VERSION,
    ))

def fill_missing_hash(cur, path):
    """Only enrich a still-current indexed file. Never infer a move or deletion."""
    row = get_file_by_path(cur, path)
    if not row or row.get("deleted_at") is not None:
        raise ValueError("backfill_record_missing")
    if row.get("content_sha256"):
        return
    before = os.stat(path)
    if (before.st_size <= 0 or not observed_file_state_is_unchanged(
            row, size_bytes=before.st_size, modified_at_fs=int(before.st_mtime),
            filesystem_device=before.st_dev, inode=before.st_ino)):
        raise ValueError("backfill_source_changed")
    digest = hash_full_sha256(path)
    after = os.stat(path)
    if not digest or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("backfill_hash_unavailable")
    cur.execute("""UPDATE files SET content_sha256=%s, content_sha256_at=NOW()
                   WHERE id=%s AND path=%s AND deleted_at IS NULL AND content_sha256 IS NULL
                     AND size_bytes=%s AND modified_at_fs=%s AND filesystem_device=%s AND inode=%s""",
                (digest, row["id"], path, before.st_size, int(before.st_mtime), before.st_dev, before.st_ino))
    if cur.rowcount != 1:
        raise ValueError("backfill_record_changed")
    recompute_golden_group(cur, digest, before.st_size, "hash_backfill")


def maintenance_reason(row, size, mtime, device, inode, prefix, digest):
    """Only suppress an update with positive evidence of administrative work."""
    if not row or row.get("deleted_at") is not None or row.get("size_bytes") != size:
        return None
    old = row.get("content_sha256")
    if old:
        return "equal_sha256" if digest == old else None
    if (row.get("modified_at_fs") != mtime or row.get("inode") != inode
            or row.get("filesystem_device") not in (None, device)
            or not prefix or row.get("hash_content") not in (None, prefix)):
        return None
    return "device_filled" if row.get("filesystem_device") is None else "metadata_refresh"


def process_event(cur, data):
    event = str(data.get("event", "")).lower()
    path = data.get("path")

    if not path:
        raise ValueError("Empty path")

    path = os.path.normpath(str(path))
    # Finance owns local parsing/registration; generic extraction must not read it.
    from core.finance.privacy import protected_path
    if protected_path(path):
        if data.get("backfill_job"):
            raise ValueError("backfill_source_protected")
        return
    if data.get("backfill_job") or data.get("source") == "hash_backfill":
        return fill_missing_hash(cur, path)

    if "delete" in event:
        reason = data.get("reason") if data.get("source") == "filesystem_watcher" else None
        guarded = reason in ("moved_to_recycle", "cloud_sync_source_missing")
        if data.get("source") == "polling_scanner" or guarded:
            root = data.get("scan_root")
            if root and not os.path.isdir(root):
                raise OSError("Reconciliation root unavailable")
            try:
                os.lstat(path)
            except FileNotFoundError:
                pass
            else:
                return  # Reappeared while queued, including broken symlinks.
        cur.execute("""
            UPDATE files SET
                deleted_at = NOW(),
                updated_at = NOW(),
                last_mutation_type = 'DELETED'
            WHERE path = %s
              AND deleted_at IS NULL
            RETURNING id, content_sha256, size_bytes
        """, (path,))
        row = cur.fetchone()
        if row:
            insert_file_event(
                cur, file_id=row["id"], event_type="DELETED",
                source=data.get("source", "polling_scanner"),
                old_path=path, scan_session_id=data.get("scan_session_id"),
                reason=reason if guarded else None,
            )
            recompute_golden_group(
                cur, row["content_sha256"], row["size_bytes"],
                data.get("source", "polling_scanner"),
            )
        logger.info("Deleted: %s", path)
        return

    if not os.path.exists(path):
        cur.execute("""
            UPDATE files SET
                deleted_at = NOW(),
                updated_at = NOW(),
                last_mutation_type = 'DELETED'
            WHERE path = %s
              AND deleted_at IS NULL
            RETURNING id, content_sha256, size_bytes
        """, (path,))
        row = cur.fetchone()
        if row:
            insert_file_event(
                cur, file_id=row["id"], event_type="DELETED",
                source=data.get("source", "polling_scanner"),
                old_path=path, reason="path_missing",
                scan_session_id=data.get("scan_session_id"),
            )
            recompute_golden_group(
                cur, row["content_sha256"], row["size_bytes"],
                data.get("source", "polling_scanner"),
            )
        logger.warning("Missing file, marked deleted: %s", path)
        return

    filename = os.path.basename(path)
    extension = os.path.splitext(filename)[1].lstrip(".").lower() or None

    stat = os.stat(path)
    size_bytes = stat.st_size
    modified_at_fs = int(stat.st_mtime)
    inode = stat.st_ino
    filesystem_device = stat.st_dev

    existing_file = get_file_by_path(cur, path)
    if not FORCE_FULL and observed_file_state_is_unchanged(
        existing_file,
        size_bytes=size_bytes,
        modified_at_fs=modified_at_fs,
        filesystem_device=filesystem_device,
        inode=inode,
    ):
        logger.info("No material change; watcher/scanner event ignored: %s", path)
        return

    folder_path = os.path.dirname(path)
    folder_id = upsert_folder(cur, folder_path)

    if not folder_id:
        raise RuntimeError(f"No folder_id for {folder_path}")

    hash_path = xxhash.xxh64(path).hexdigest()
    hash_content = hash_first_1024(path)
    mime = get_mime(path)
    if size_bytes > 0 and (extension in FULL_HASH_EXTENSIONS or
                           (existing_file and existing_file.get("content_sha256"))):
        content_sha256 = hash_full_sha256(path)
        if existing_file and existing_file.get("content_sha256") and not content_sha256:
            raise OSError("Cannot verify prior content")
    else:
        content_sha256 = None

    maintenance = maintenance_reason(existing_file, size_bytes, modified_at_fs,
                                     filesystem_device, inode, hash_content, content_sha256)
    if maintenance:
        after = os.stat(path)
        if (after.st_size, after.st_mtime_ns, after.st_ino, after.st_dev) != (
                stat.st_size, stat.st_mtime_ns, inode, filesystem_device):
            raise OSError("File changed during metadata verification")
    values = (
        folder_id,
        filename,
        extension,
        size_bytes,
        modified_at_fs,
        filesystem_device,
        inode,
        path,
        data.get("source", "polling_scanner"),
        hash_path,
        hash_content,
        content_sha256,
        mime,
    )

    rename_candidate = None
    identity_match = None
    if not existing_file:
        identity_match = evaluate_identity_match(
            cur, path, filesystem_device, inode, size_bytes, modified_at_fs, hash_content
        )
        if identity_match["decision"] == "auto_linked":
            rename_candidate = identity_match["candidate"]
    prior_record = rename_candidate or existing_file
    old_group = (
        (prior_record.get("content_sha256"), prior_record.get("size_bytes"))
        if prior_record and prior_record.get("content_sha256")
        else None
    )

    if rename_candidate:
        mutation_type = classify_rename_mutation(rename_candidate["path"], path)
        cur.execute("""
            UPDATE files SET
                folder_id          = %s,
                filename           = %s,
                extension          = %s,
                size_bytes         = %s,
                modified_at_fs     = %s,
                filesystem_device  = %s,
                inode              = %s,
                path               = %s,
                source             = %s,
                hash_path          = %s,
                hash_content       = %s,
                content_sha256     = %s,
                content_sha256_at  = CASE WHEN %s IS NULL THEN NULL ELSE NOW() END,
                mime_type          = %s,
                last_mutation_type = %s,
                updated_at         = NOW(),
                deleted_at         = NULL
            WHERE id = %s
            RETURNING id
        """, values[:-1] + (content_sha256, values[-1], mutation_type, rename_candidate["id"]))
        logger.info(
            "%s: %s -> %s",
            mutation_type.title(),
            rename_candidate["path"],
            path,
        )
    elif maintenance:
        mutation_type = "INDEX_METADATA_FILLED"
        cur.execute("""UPDATE files SET modified_at_fs=%s, filesystem_device=%s, inode=%s,
                       hash_content=COALESCE(%s,hash_content), mime_type=%s, content_sha256=%s,
                       content_sha256_at=CASE WHEN %s IS NULL THEN content_sha256_at ELSE NOW() END
                       WHERE id=%s AND path=%s AND deleted_at IS NULL AND size_bytes=%s
                         AND modified_at_fs IS NOT DISTINCT FROM %s
                         AND inode IS NOT DISTINCT FROM %s
                         AND filesystem_device IS NOT DISTINCT FROM %s
                         AND content_sha256 IS NOT DISTINCT FROM %s
                       RETURNING id""",
                    (modified_at_fs, filesystem_device, inode, hash_content, mime, content_sha256,
                     content_sha256, existing_file["id"], path, size_bytes, existing_file["modified_at_fs"],
                     existing_file["inode"], existing_file.get("filesystem_device"),
                     existing_file.get("content_sha256")))
        if cur.rowcount != 1:
            raise RuntimeError("Metadata record changed during reconciliation")
    else:
        mutation_type = classify_path_mutation(existing_file)
        cur.execute("""
            INSERT INTO files (
                folder_id, filename, extension, size_bytes,
                modified_at_fs, filesystem_device, inode,
                path, source, hash_path, hash_content,
                content_sha256, content_sha256_at, mime_type, deleted_at,
                last_mutation_type
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    CASE WHEN %s IS NULL THEN NULL ELSE NOW() END,%s,NULL,%s)
            ON CONFLICT (path) DO UPDATE SET
                folder_id          = EXCLUDED.folder_id,
                filename           = EXCLUDED.filename,
                extension          = EXCLUDED.extension,
                size_bytes         = EXCLUDED.size_bytes,
                modified_at_fs     = EXCLUDED.modified_at_fs,
                filesystem_device  = EXCLUDED.filesystem_device,
                inode              = EXCLUDED.inode,
                source             = EXCLUDED.source,
                hash_path          = EXCLUDED.hash_path,
                hash_content       = EXCLUDED.hash_content,
                content_sha256     = EXCLUDED.content_sha256,
                content_sha256_at  = EXCLUDED.content_sha256_at,
                mime_type          = EXCLUDED.mime_type,
                last_mutation_type = EXCLUDED.last_mutation_type,
                updated_at         = NOW(),
                deleted_at         = NULL
            RETURNING id
        """, values[:-1] + (content_sha256, values[-1], mutation_type))
    file_id = cur.fetchone()["id"]
    insert_file_event(
        cur,
        file_id=file_id,
        candidate_file_id=rename_candidate["id"] if rename_candidate else None,
        event_type=mutation_type,
        reason=maintenance,
        signals=({
            "size_changed": existing_file.get("size_bytes") != size_bytes,
            "mtime_changed": existing_file.get("modified_at_fs") != modified_at_fs,
            "device_filled": existing_file.get("filesystem_device") is None,
            "sha256_equal": (existing_file["content_sha256"] == content_sha256
                             if existing_file.get("content_sha256") and content_sha256 else None),
        } if existing_file else {}),
        source=data.get("source", "polling_scanner"),
        old_path=rename_candidate["path"] if rename_candidate else None,
        new_path=path,
        decision="auto_linked" if rename_candidate else "state_updated",
        scan_session_id=data.get("scan_session_id"),
    )
    if identity_match and identity_match["event_type"]:
        insert_file_event(
            cur,
            file_id=file_id,
            candidate_file_id=(
                identity_match["candidate"]["id"]
                if identity_match["candidate"] else None
            ),
            event_type=identity_match["event_type"],
            source=data.get("source", "polling_scanner"),
            old_path=(
                identity_match["candidate"]["path"]
                if identity_match["candidate"] else None
            ),
            new_path=path,
            score=identity_match["score"],
            level=identity_match["level"],
            decision=identity_match["decision"],
            signals=identity_match["signals"],
            reason=identity_match["reason"],
            scan_session_id=data.get("scan_session_id"),
        )

    affected_groups = {
        group for group in (old_group, (content_sha256, size_bytes))
        if group and group[0]
    }
    for group_sha256, group_size in sorted(affected_groups):
        recompute_golden_group(
            cur,
            group_sha256,
            group_size,
            data.get("source", "polling_scanner"),
        )

    if FORCE_FULL:
        cur.execute("DELETE FROM metadata WHERE file_id = %s", (file_id,))

    width, height = get_image_dims(path, mime)

    cur.execute("""
        INSERT INTO metadata (
            file_id, width, height, duration, missing
        )
        VALUES (%s,%s,%s,NULL,false)
        ON CONFLICT (file_id) DO UPDATE SET
            width     = EXCLUDED.width,
            height    = EXCLUDED.height,
            missing   = false
    """, (file_id, width, height))

    persist_date_evidence(
        cur,
        file_id=file_id,
        path=path,
        extension=extension,
        content_sha256=content_sha256,
        size_bytes=size_bytes,
    )

    persist_privacy_evidence(
        cur,
        file_id=file_id,
        path=path,
        extension=extension,
        content_sha256=content_sha256,
        size_bytes=size_bytes,
    )

    r.set(LAST_EVENT_KEY, utc_now(), ex=HEARTBEAT_TTL * 4)
    logger.info("Processed: %s", path)


def mark_session_job_processed(cur, data):
    session_id = data.get("scan_session_id")
    if data.get("backfill_job"):
        cur.execute("""SELECT 1 FROM files WHERE path=%s AND deleted_at IS NULL
                       AND content_sha256 IS NOT NULL""", (data["path"],))
        if not cur.fetchone():
            raise ValueError("backfill_hash_unavailable")
        cur.execute("SELECT public.advance_hash_backfill(%s,%s,false)",
                    (session_id, int(data["backfill_job"])))
        return
    if session_id:
        try:
            cur.execute("SELECT increment_jobs_processed(%s)", (session_id,))
        except Exception as exc:
            # Session accounting must never turn an otherwise valid legacy
            # metadata event into a DLQ entry.
            logger.warning("Scan session update failed: %s", exc)


def handle_message(conn, cur, source_stream, msg_id, data):
    session_id = data.get("scan_session_id")
    job = data.get("backfill_job")
    if job:
        # A delivery can be repeated after COMMIT but before Redis XACK.
        cur.execute("""SELECT 1 FROM public.hash_backfill_results
                       WHERE session_id=%s AND job_no=%s""", (session_id,int(job)))
        if cur.fetchone():
            conn.commit()
            r.xack(source_stream, GROUP_NAME, msg_id)
            return
    try:
        process_event(cur, data)
        mark_session_job_processed(cur, data)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.error("DLQ msg=%s: %s", msg_id, exc, exc_info=True)
        entry = {"original_id": msg_id, "original_stream": source_stream,
                 "data": json.dumps(data), "error": str(exc), "ts": utc_now()}
        if session_id:
            entry["scan_session_id"] = session_id
        if job:
            entry["backfill_job"] = job
        r.xadd(DLQ_STREAM, entry)
        if job:
            cur.execute("SELECT public.advance_hash_backfill(%s,%s,true)",
                        (session_id, int(job)))
            conn.commit()
    # Never acknowledge a failed DLQ write or an uncommitted outcome.
    r.xack(source_stream, GROUP_NAME, msg_id)


def main():
    if not acquire_lock():
        return

    heartbeat("started")
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    ensure_group(STREAM_KEY)
    ensure_group(REALTIME_STREAM_KEY)
    logger.info("Worker started")

    try:
        while True:
            refresh_lock()
            heartbeat("waiting")

            try:
                resp = read_next_batch()
            except redis.exceptions.ResponseError as e:
                if "NOGROUP" in str(e):
                    logger.warning("NOGROUP detected, recreating group")
                    ensure_group(STREAM_KEY)
                    ensure_group(REALTIME_STREAM_KEY)
                    continue
                raise

            if not resp:
                continue

            heartbeat("processing")

            for source_stream, msgs in resp:
                for msg_id, data in msgs:
                    handle_message(conn, cur, source_stream, msg_id, data)

    finally:
        heartbeat("stopped")
        release_lock()


if __name__ == "__main__":
    main()
