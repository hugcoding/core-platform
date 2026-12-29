#!/usr/bin/env python3
import os
import posixpath
import time
import socket
import logging
import uuid
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis
import psycopg2

from core.finance.privacy import protected_path
from core.metadata.temporary_files import is_temporary_file

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("scanner")

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))

SCAN_ROOT = os.getenv("SCAN_ROOT", "/volume1")
SCAN_ROOTS = tuple(
    posixpath.normpath(path.strip())
    for path in os.getenv("SCAN_ROOTS", "").split(",")
    if path.strip()
)
SCAN_INTERVAL = max(1, int(os.getenv("SCAN_INTERVAL", "600")))
FULL_SCAN_INTERVAL = max(SCAN_INTERVAL, int(os.getenv("FULL_SCAN_INTERVAL", "3600")))
MISSING_SCAN_THRESHOLD = max(1, int(os.getenv("MISSING_SCAN_THRESHOLD", "2")))

STREAM_KEY = os.getenv("STREAM_KEY", "scan_stream")
LOCK_KEY = "scanner:lock:event"
LOCK_TTL = 90

HEARTBEAT_KEY = "scanner:heartbeat"
HEARTBEAT_STATUS_KEY = "scanner:heartbeat:status"
LAST_SCAN_KEY = "scanner:last_scan"
LAST_FULL_SCAN_KEY = "scanner:last_full_scan"
LAST_INTERVAL_SCAN_KEY = "scanner:last_interval_scan"
LAST_INTERVAL_ROOT_KEY = "scanner:last_interval_root"
INTERVAL_ROOT_INDEX_KEY = "scanner:interval:root_index"
DIRTY_ROOTS_KEY = "scanner:dirty_roots"
FULL_SCAN_REQUEST_KEY = "scanner:request:full"
SETTINGS_KEY = "scanner:runtime_settings"
DEFERRED_ROOTS_KEY = "scanner:deferred_roots"
HASH_BACKFILL_REQUEST_KEY = "scanner:request:hash_backfill"
HEARTBEAT_TTL = 120
FULL_HASH_EXTENSIONS = (
    "doc", "docx", "odt", "rtf", "txt", "md", "pdf",
    "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp",
)

CONSUMER_NAME = socket.gethostname()
SIGNATURE_PREFIX = "scanner:sig:"
STATE_SEPARATOR = "\n"

IGNORE_PREFIXES = ("@", ".", "#")
IGNORE_NAMES = {"tmp", "lost+found"}
IGNORE_CONTAINS = (
    "/@eaDir/",
    "/#recycle/",
    "/.Trash/",
    "/docker/postgres/",
    "/docker/redis/",
)

r = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    decode_responses=True,
    socket_timeout=30,
    socket_connect_timeout=10,
    retry_on_timeout=True,
)

_db_conn = None


def get_db():
    global _db_conn
    if _db_conn is None or _db_conn.closed:
        _db_conn = psycopg2.connect(
            host=os.getenv("DB_HOST"),
            port=int(os.getenv("DB_PORT", "5432")),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASS"),
            dbname=os.getenv("DB_NAME"),
        )
        _db_conn.autocommit = True
    return _db_conn


def session_call(query, params=(), fetch=False):
    """Run scan bookkeeping independently of the required full-scan snapshot."""
    try:
        with get_db().cursor() as cur:
            cur.execute(query, params)
            row = cur.fetchone() if fetch else None
            return row[0] if row else None
    except Exception as exc:
        logger.warning("Scan session update failed: %s", exc)
        return None


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def default_runtime_settings():
    return {
        "incremental_polling_enabled": False,
        "dirty_parent_levels": 1,
        "dirty_min_depth": 3,
        "dirty_settle_seconds": 60,
        "full_scan_time": "02:30",
        "timezone": "Europe/Amsterdam",
        "missed_full_scan_policy": "next_window",
        "full_scan_window_minutes": 30,
    }


def load_runtime_settings():
    settings = default_runtime_settings()
    try:
        row = session_call(
            "SELECT configuration::text FROM public.scan_runtime_settings WHERE id = 1",
            fetch=True,
        )
        if row:
            settings.update(json.loads(row))
            r.set(SETTINGS_KEY, json.dumps(settings, separators=(",", ":")))
        else:
            cached = r.get(SETTINGS_KEY)
            if cached:
                settings.update(json.loads(cached))
    except (TypeError, ValueError, redis.RedisError):
        logger.warning("Unable to load runtime settings; using safe defaults")
    return settings


def scheduled_full_scan_due(now, settings, last_full=None):
    try:
        zone = ZoneInfo(str(settings["timezone"]))
        hour, minute = (int(value) for value in str(settings["full_scan_time"]).split(":"))
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        return False
    local_now = now.astimezone(zone)
    scheduled = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    window = timedelta(minutes=max(1, int(settings.get("full_scan_window_minutes", 30))))
    in_window = scheduled <= local_now < scheduled + window
    if not in_window:
        if settings.get("missed_full_scan_policy") != "run_immediately" or local_now < scheduled + window:
            return False
    if last_full:
        try:
            if datetime.fromisoformat(last_full).astimezone(zone).date() == local_now.date():
                return False
        except ValueError:
            pass
    return True


def should_skip_path(path):
    parts = path.split(os.sep)
    for part in parts:
        if not part:
            continue
        if part in IGNORE_NAMES:
            return True
        if part.startswith(IGNORE_PREFIXES):
            return True
    return any(x in path for x in IGNORE_CONTAINS)


def heartbeat(status="running"):
    try:
        r.set(HEARTBEAT_KEY, utc_now(), ex=HEARTBEAT_TTL)
        r.set(HEARTBEAT_STATUS_KEY, status, ex=HEARTBEAT_TTL)
    except Exception as e:
        logger.warning("Heartbeat failed: %s", e)


def acquire_lock():
    owner = r.get(LOCK_KEY)
    if owner and owner != CONSUMER_NAME:
        owner_hb = r.get(HEARTBEAT_KEY)
        if owner_hb:
            logger.warning("Scanner already running: owner=%s heartbeat=%s", owner, owner_hb)
            return False
        logger.warning("Stale scanner lock found: owner=%s, taking over", owner)
        r.delete(LOCK_KEY)

    ok = r.set(LOCK_KEY, CONSUMER_NAME, nx=True, ex=LOCK_TTL)
    if not ok:
        logger.warning("Scanner lock busy: %s", r.get(LOCK_KEY))
        return False

    logger.info("Scanner lock acquired by %s", CONSUMER_NAME)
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


def discover_roots():
    if not os.path.isdir(SCAN_ROOT):
        logger.error("SCAN_ROOT does not exist: %s", SCAN_ROOT)
        return []

    if SCAN_ROOTS:
        scan_root = posixpath.normpath(SCAN_ROOT)
        roots = []
        for path in SCAN_ROOTS:
            if not (path == scan_root or path.startswith(scan_root + "/")):
                logger.error("Configured scan root is outside SCAN_ROOT: %s", path)
                continue
            if not os.path.isdir(path):
                logger.error("Configured scan root does not exist: %s", path)
                continue
            if should_skip_path(path):
                logger.error("Configured scan root is excluded by safety rules: %s", path)
                continue
            roots.append(path)
        return sorted(set(roots))

    roots = []
    for name in os.listdir(SCAN_ROOT):
        path = os.path.join(SCAN_ROOT, name)
        if not os.path.isdir(path):
            continue
        if name in IGNORE_NAMES or name.startswith(IGNORE_PREFIXES):
            continue
        if should_skip_path(path):
            continue
        roots.append(path)

    roots.sort()
    return roots


def file_signature(path, st):
    return f"{int(st.st_mtime)}:{st.st_size}:{st.st_ino}"


def parse_file_state(raw):
    if not raw:
        return None, None, 0

    parts = str(raw).split(STATE_SEPARATOR, 2)
    signature = parts[0]
    scan_id = (parts[1] or None) if len(parts) > 1 else None

    try:
        missing_scans = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        missing_scans = 0

    return signature, scan_id, missing_scans


def encode_file_state(signature, scan_id, missing_scans=0):
    return STATE_SEPARATOR.join((signature, scan_id or "", str(missing_scans)))


def changed(path, signature, scan_id, full_sweep=True):
    key = SIGNATURE_PREFIX + path
    old_signature, last_full_sweep, _ = parse_file_state(r.get(key))
    if full_sweep:
        last_full_sweep = scan_id
    r.set(key, encode_file_state(signature, last_full_sweep))
    return old_signature != signature


def mark_seen(path, scan_id):
    key = SIGNATURE_PREFIX + path
    signature, _, _ = parse_file_state(r.get(key))
    if signature is not None:
        r.set(key, encode_file_state(signature, scan_id))


def load_active_index(roots):
    """One bounded snapshot. Never interpret database failure as an empty index."""
    if not roots:
        return {}
    prefixes = [root.rstrip("/") + "/" for root in roots]
    filters = " OR ".join("starts_with(path, %s)" for _ in prefixes)
    with get_db().cursor() as cur:
        cur.execute(
            "SELECT path, size_bytes, modified_at_fs, inode, filesystem_device "
            "FROM public.files WHERE deleted_at IS NULL AND (" + filters + ")",
            tuple(prefixes),
        )
        return {row[0]: row[1:] for row in cur}


def reconcile_missing(scan_id, *, unseen, session_id=None, root_scope=None, threshold=None, report=None):
    checked = 0
    deleted = 0
    threshold = MISSING_SCAN_THRESHOLD if threshold is None else max(1, threshold)
    prefix = root_scope.rstrip("/") + "/" if root_scope else ""
    candidates = {path for path in unseen if path.startswith(prefix)}
    # Redis SCAN may repeat keys. Only PostgreSQL can supply DELETE candidates.
    for key in r.scan_iter(match=SIGNATURE_PREFIX + prefix + "*", count=1000):
        path = key[len(SIGNATURE_PREFIX):]
        if not path.startswith(prefix) or path in candidates:
            continue
        if parse_file_state(r.get(key))[1] != scan_id:
            r.delete(key)
            if report is not None:
                report["evicted"] += 1

    for path in sorted(candidates):
        if (posixpath.normpath(path) != path or should_skip_path(path)
                or is_temporary_file(path) or protected_path(path)):
            continue
        key = SIGNATURE_PREFIX + path
        signature, last_seen_scan, missing_scans = parse_file_state(r.get(key))
        if last_seen_scan == scan_id:
            continue
        try:
            os.lstat(path)
        except FileNotFoundError:
            pass
        except OSError:
            if report is not None:
                report["unverified"] += 1
            mark_seen(path, scan_id)
            continue
        else:
            if report is not None:
                report["unverified"] += 1
            mark_seen(path, scan_id)
            continue

        checked += 1
        missing_scans += 1

        if missing_scans < threshold:
            r.set(key, encode_file_state(signature or "missing", scan_id, missing_scans))
            continue

        r.xadd(STREAM_KEY, {
            "event": "DELETE",
            "scan_root": root_scope or "",
            "path": path,
            "source": "polling_scanner",
            "ts": utc_now(),
            "scan_session_id": str(session_id or ""),
        })
        r.delete(key)
        deleted += 1

    return checked, deleted


def raise_walk_error(error):
    raise error


def select_interval_root(roots):
    if not roots:
        return None
    try:
        index = int(r.get(INTERVAL_ROOT_INDEX_KEY) or 0)
    except (TypeError, ValueError):
        index = 0
    root = roots[index % len(roots)]
    r.set(INTERVAL_ROOT_INDEX_KEY, str((index + 1) % len(roots)))
    return root


def select_dirty_root(roots, settle_seconds=0, now=None):
    dirty = r.hgetall(DIRTY_ROOTS_KEY)
    now = now or datetime.now(timezone.utc)
    candidates = []
    for root, marked_at in dirty.items():
        if not any(root == allowed or root.startswith(allowed.rstrip("/") + "/") for allowed in roots):
            continue
        try:
            age = (now - datetime.fromisoformat(marked_at)).total_seconds()
            if age < settle_seconds:
                continue
        except ValueError:
            pass
        candidates.append((marked_at, root))
    if not candidates:
        return None, None
    marked_at, root = min(candidates)
    return root, marked_at


def clear_dirty_root(root, expected_marker):
    script = """
    if redis.call('HGET', KEYS[1], ARGV[1]) == ARGV[2] then
        return redis.call('HDEL', KEYS[1], ARGV[1])
    end
    return 0
    """
    return bool(r.eval(script, 1, DIRTY_ROOTS_KEY, root, expected_marker))


def _scan_roots(
    roots,
    scan_id,
    session_id,
    full_sweep,
    scan_type=None,
    reconcile_scope=None,
    missing_threshold=None,
):
    scan_type = scan_type or ("full" if full_sweep else "interval")
    logger.info("Starting %s scan roots=%s", scan_type, ", ".join(roots))

    discovered = 0
    enqueued = 0

    index = load_active_index(roots) if full_sweep else {}
    report = dict(new=0, changed=0, cache_only=0, evicted=0, unverified=0)
    unseen = set(index)
    for root_base in roots:
        if protected_path(root_base):
            continue
        root_started = time.time()
        root_discovered = 0
        root_enqueued = 0
        heartbeat("scanning")
        refresh_lock()

        for root, dirs, files in os.walk(root_base, onerror=raise_walk_error):
            dirs[:] = [
                d for d in dirs
                if d not in IGNORE_NAMES
                and not d.startswith(IGNORE_PREFIXES)
                and not should_skip_path(os.path.join(root, d))
                and not protected_path(os.path.join(root, d))
            ]

            for filename in files:
                path = os.path.join(root, filename)

                if should_skip_path(path) or is_temporary_file(filename) or protected_path(path):
                    continue

                unseen.discard(path)
                try:
                    st = os.stat(path)
                except FileNotFoundError:
                    report["unverified"] += 1
                    continue
                except PermissionError:
                    report["unverified"] += 1
                    if full_sweep:
                        mark_seen(path, scan_id)
                    logger.warning("Permission denied: %s", path)
                    continue
                except Exception as e:
                    report["unverified"] += 1
                    if full_sweep:
                        mark_seen(path, scan_id)
                    logger.warning("stat failed: %s err=%s", path, e)
                    continue

                discovered += 1
                root_discovered += 1
                if root_discovered % 1000 == 0:
                    heartbeat("scanning")
                    refresh_lock()
                sig = file_signature(path, st)

                needs_upsert = changed(path, sig, scan_id, full_sweep=full_sweep)
                if full_sweep:
                    observed = (st.st_size, int(st.st_mtime), st.st_ino, st.st_dev)
                    if path not in index:
                        report["new"] += 1
                    elif index[path] != observed:
                        report["changed"] += 1
                    elif needs_upsert:
                        report["cache_only"] += 1
                    needs_upsert = index.get(path) != observed
                if not needs_upsert:
                    continue

                r.xadd(STREAM_KEY, {
                    "event": "UPSERT",
                    "path": path,
                    "source": "polling_scanner",
                    "mtime": str(int(st.st_mtime)),
                    "size": str(st.st_size),
                    "inode": str(st.st_ino),
                    "ts": utc_now(),
                    "scan_session_id": str(session_id or ""),
                })
                enqueued += 1
                root_enqueued += 1

        logger.info(
            "Root done: type=%s root=%s discovered=%s enqueued=%s elapsed=%.1fs",
            scan_type,
            root_base,
            root_discovered,
            root_enqueued,
            time.time() - root_started,
        )

    if full_sweep:
        if any(not os.path.isdir(root) for root in roots):
            raise OSError("Scan root unavailable before reconciliation")
        scopes = [reconcile_scope] if reconcile_scope else roots
        results = [
            reconcile_missing(
                scan_id,
                session_id=session_id,
                root_scope=scope,
                unseen=unseen,
                report=report,
                threshold=missing_threshold,
            )
            for scope in scopes
        ]
        missing = sum(result[0] for result in results)
        deleted = sum(result[1] for result in results)
    else:
        missing, deleted = 0, 0

    if session_id:
        if full_sweep and scan_type == "full":
            report.update(absent=missing, deletes=deleted, discovered=discovered)
            try:
                r.set(f"scanner:reconciliation:{session_id}", json.dumps(report), ex=30 * 86400)
            except Exception:
                logger.warning("Could not publish reconciliation counts", exc_info=True)
        session_call("SELECT increment_files_discovered(%s, %s)", (session_id, discovered))
        session_call("SELECT increment_jobs_enqueued(%s, %s)", (session_id, enqueued + deleted))
        session_call("SELECT finish_scan_session(%s)", (session_id,))

    finished_at = utc_now()
    r.set(LAST_SCAN_KEY, finished_at, ex=HEARTBEAT_TTL * 4)
    if scan_type == "full":
        r.set(LAST_FULL_SCAN_KEY, finished_at)
    else:
        r.set(LAST_INTERVAL_SCAN_KEY, finished_at)
        r.set(LAST_INTERVAL_ROOT_KEY, roots[0] if roots else "")
    return discovered, enqueued, missing, deleted


def run_scan(
    scan_type,
    roots,
    *,
    full_sweep=None,
    reconcile_scope=None,
    missing_threshold=None,
):
    scan_id = uuid.uuid4().hex
    session_id = session_call("SELECT create_scan_session(%s)", (scan_type,), fetch=True)
    if full_sweep is None:
        full_sweep = scan_type == "full"
    try:
        return _scan_roots(
            roots,
            scan_id,
            session_id,
            full_sweep=full_sweep,
            scan_type=scan_type,
            reconcile_scope=reconcile_scope,
            missing_threshold=missing_threshold,
        )
    except Exception:
        if session_id:
            session_call(
                "UPDATE scan_sessions SET status = 'failed', finished_at = NOW() WHERE id = %s",
                (session_id,),
            )
        raise


def scan_once():
    """Run a complete reconciliation sweep (backward-compatible entry point)."""
    roots = discover_roots()
    if not roots:
        raise RuntimeError("Full scan aborted: no scan roots discovered")
    result = run_scan("full", roots)
    r.delete(DEFERRED_ROOTS_KEY)
    return result


def scan_interval_once(settings=None):
    roots = discover_roots()
    settings = settings or default_runtime_settings()
    dirty_root, dirty_marker = select_dirty_root(
        roots, settle_seconds=int(settings.get("dirty_settle_seconds", 60))
    )
    if not dirty_root and not settings.get("incremental_polling_enabled", False):
        return None
    root = dirty_root or select_interval_root(roots)
    if dirty_root:
        result = run_scan(
            "interval",
            [dirty_root],
            full_sweep=False,
        )
    else:
        result = run_scan("interval", [root] if root else [])
    if dirty_root:
        if clear_dirty_root(dirty_root, dirty_marker):
            logger.info("Dirty root reconciled: %s", dirty_root)
        else:
            logger.info("Dirty root changed during reconciliation; keeping marker: %s", dirty_root)
    return result


def consume_full_scan_request():
    requested_at = r.get(FULL_SCAN_REQUEST_KEY)
    if not requested_at:
        return False
    r.delete(FULL_SCAN_REQUEST_KEY)
    logger.info("Manual full scan requested at %s", requested_at)
    return True


def consume_hash_backfill_request():
    source = r.get(HASH_BACKFILL_REQUEST_KEY)
    if not source:
        return None
    r.delete(HASH_BACKFILL_REQUEST_KEY)
    logger.info("Document hash backfill requested for %s", source)
    return source


def run_hash_backfill(source):
    source = posixpath.normpath(source)
    scan_root = posixpath.normpath(SCAN_ROOT)
    if not source.startswith(scan_root + "/"):
        raise ValueError(f"Hash backfill source must be below {SCAN_ROOT}: {source}")
    # Autocommit publishes the session before Redis can deliver any job.
    # Never use the best-effort session_call fallback for a targeted request.
    with get_db().cursor() as cur:
        cur.execute("""INSERT INTO scan_sessions(id,type,backfill_source)
                       VALUES (gen_random_uuid(),'hash_backfill',%s) RETURNING id""", (source,))
        session_id = cur.fetchone()[0]
        queued = 0
        phase = "selection_failed"
        try:
            cur.execute("""SELECT path FROM files
                WHERE deleted_at IS NULL AND content_sha256 IS NULL AND size_bytes > 0
                  AND LOWER(COALESCE(extension, '')) = ANY(%s)
                  AND (path = %s OR starts_with(path, %s)) ORDER BY id""",
                (list(FULL_HASH_EXTENSIONS), source, source + "/"))
            paths = [path for (path,) in cur.fetchall()
                     if not is_temporary_file(path) and not protected_path(path)]
            cur.execute("UPDATE scan_sessions SET files_discovered=%s WHERE id=%s",
                        (len(paths), session_id))
            phase = "enqueue_failed"
            requested_at = utc_now()
            for number, path in enumerate(paths, 1):
                if number % 100 == 0:
                    refresh_lock()
                    heartbeat("running")
                # Count only confirmed XADDs, including on partial failure.
                r.xadd(STREAM_KEY, {"event": "UPSERT", "path": path,
                    "source": "hash_backfill", "ts": requested_at,
                    "scan_session_id": str(session_id), "backfill_job": str(number)})
                queued += 1
        except Exception:
            cur.execute("SELECT public.advance_hash_backfill(%s, queued=>%s, producer_error=>%s)",
                        (session_id, queued, phase))
            raise
        cur.execute("SELECT public.advance_hash_backfill(%s, queued=>%s)", (session_id, queued))
    logger.info("Hash backfill submitted session=%s enqueued=%s", session_id, queued)
    return queued


def wait_for_next_scan(seconds):
    """Wait interruptibly so a manual full request is picked up promptly."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if r.get(FULL_SCAN_REQUEST_KEY) or r.get(HASH_BACKFILL_REQUEST_KEY):
            return
        heartbeat("idle")
        refresh_lock()
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def main():
    if not acquire_lock():
        return

    heartbeat("started")
    logger.info(
        "Starting polling scanner on %s interval=%ss full_interval=%ss",
        SCAN_ROOT,
        SCAN_INTERVAL,
        FULL_SCAN_INTERVAL,
    )
    try:
        while True:
            refresh_lock()
            heartbeat("running")

            started = time.time()
            try:
                settings = load_runtime_settings()
                backfill_source = consume_hash_backfill_request()
                if backfill_source:
                    enqueued = run_hash_backfill(backfill_source)
                    discovered, missing, deleted = enqueued, 0, 0
                    scan_type = "hash_backfill"
                elif consume_full_scan_request() or scheduled_full_scan_due(
                    datetime.now(timezone.utc), settings, r.get(LAST_FULL_SCAN_KEY)
                ):
                    discovered, enqueued, missing, deleted = scan_once()
                    scan_type = "full"
                elif r.hlen(DIRTY_ROOTS_KEY) or settings.get("incremental_polling_enabled", False):
                    interval_result = scan_interval_once(settings)
                    if interval_result is None:
                        heartbeat("settling")
                        wait_for_next_scan(min(SCAN_INTERVAL, 30))
                        continue
                    discovered, enqueued, missing, deleted = interval_result
                    scan_type = "interval"
                else:
                    heartbeat("idle")
                    wait_for_next_scan(min(SCAN_INTERVAL, 30))
                    continue
                elapsed = time.time() - started
                heartbeat("idle")
                logger.info(
                    "Scan done: type=%s discovered=%s enqueued=%s missing=%s deleted=%s elapsed=%.1fs",
                    scan_type,
                    discovered,
                    enqueued,
                    missing,
                    deleted,
                    elapsed,
                )
            except Exception as e:
                heartbeat("error")
                logger.exception("Scan loop failed: %s", e)

            wait_for_next_scan(min(SCAN_INTERVAL, 30))

    finally:
        heartbeat("stopped")
        release_lock()


if __name__ == "__main__":
    main()
