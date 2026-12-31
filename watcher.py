#!/usr/bin/env python3
import logging
import os
import socket
import threading
import time
import json
from datetime import datetime, timezone

import redis
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from core.metadata.temporary_files import is_temporary_file


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("watcher")

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
SCAN_ROOT = os.path.normpath(os.getenv("SCAN_ROOT", "/volume1"))
WATCH_ROOTS = tuple(
    os.path.normpath(path.strip())
    for path in os.getenv("WATCH_ROOTS", "/volume1/data").split(",")
    if path.strip()
)
STREAM_KEY = os.getenv("STREAM_KEY", "scan_stream_realtime")
DEBOUNCE_SECONDS = max(1, int(os.getenv("WATCHER_DEBOUNCE_SECONDS", "2")))
HEARTBEAT_TTL = max(30, int(os.getenv("WATCHER_HEARTBEAT_TTL", "120")))

HEARTBEAT_KEY = "watcher:heartbeat"
HEARTBEAT_STATUS_KEY = "watcher:heartbeat:status"
LAST_EVENT_KEY = "watcher:last_event"
RECOVERY_ROOTS_KEY = "watcher:recovery_roots"
DIRTY_ROOTS_KEY = "scanner:dirty_roots"
DEFERRED_ROOTS_KEY = "scanner:deferred_roots"
SETTINGS_KEY = "scanner:runtime_settings"
DEBOUNCE_PREFIX = "watcher:dedupe:"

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


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def should_skip_path(path):
    path = os.path.normpath(path)
    parts = path.split(os.sep)
    for part in parts:
        if not part:
            continue
        if part in IGNORE_NAMES or part.startswith(IGNORE_PREFIXES):
            return True
    return any(value in path for value in IGNORE_CONTAINS)


def runtime_settings():
    defaults = {"dirty_parent_levels": 1, "dirty_min_depth": 3}
    try:
        raw = r.get(SETTINGS_KEY)
        if raw:
            defaults.update(json.loads(raw))
    except Exception:
        logger.warning("Invalid runtime scan settings; using safe defaults")
    return defaults


def watch_root_for_path(path):
    path = os.path.normpath(path)
    matches = [root for root in WATCH_ROOTS if path == root or path.startswith(root + os.sep)]
    return max(matches, key=len) if matches else None


def scope_for_path(path, settings=None):
    settings = settings or runtime_settings()
    watch_root = watch_root_for_path(path)
    if not watch_root:
        return None, "outside_watch_roots"
    scope = os.path.dirname(os.path.normpath(path))
    for _ in range(max(0, int(settings["dirty_parent_levels"]))):
        if scope == watch_root:
            break
        scope = os.path.dirname(scope)
    relative = os.path.relpath(scope, watch_root)
    depth = 0 if relative == os.curdir else len(relative.split(os.sep))
    if depth < max(1, int(settings["dirty_min_depth"])):
        return scope, "too_broad"
    return scope, None


def mark_dirty(path):
    scope, reason = scope_for_path(path)
    if not scope:
        return
    marker = utc_now()
    if reason:
        r.hset(DEFERRED_ROOTS_KEY, scope, json.dumps({"marked_at": marker, "reason": reason}))
        return
    current = r.hgetall(DIRTY_ROOTS_KEY)
    for existing in current:
        if scope == existing or scope.startswith(existing + os.sep):
            r.hset(DIRTY_ROOTS_KEY, existing, marker)
            return
    for existing in current:
        if existing.startswith(scope + os.sep):
            r.hdel(DIRTY_ROOTS_KEY, existing)
    r.hset(DIRTY_ROOTS_KEY, scope, marker)


def schedule_startup_recovery():
    roots = []
    for path in WATCH_ROOTS:
        if (
            os.path.commonpath((SCAN_ROOT, path)) != SCAN_ROOT
            or not os.path.isdir(path)
            or should_skip_path(path)
        ):
            continue
        roots.append(path)
        r.hset(DEFERRED_ROOTS_KEY, path, json.dumps({
            "marked_at": utc_now(), "reason": "watcher_startup_recovery",
        }))
    r.set(RECOVERY_ROOTS_KEY, len(roots))
    return roots


def in_recycle(path):
    return "#recycle" in os.path.normpath(path).split(os.sep)


def in_cloud_sync_workdir(path):
    directory = os.path.normpath(path) + os.sep
    return os.sep + os.path.join("@eaDir", "@tmp", "cloud-syncd.work.dir", "") in directory


def publish(event, path, old_path=None, *, boundary_reason=None):
    path = os.path.normpath(path)
    if event == "MOVE" and old_path:
        old_path = os.path.normpath(old_path)
        if in_recycle(path):
            # Only the visible source disappears. Never index the recycle tree.
            if not watch_root_for_path(old_path) or should_skip_path(old_path) or is_temporary_file(old_path):
                return False
            event, path, old_path = "DELETE", old_path, None
            boundary_reason = "moved_to_recycle"
        elif in_recycle(old_path):
            if not watch_root_for_path(path):
                return False
            event, old_path = "UPSERT", None
            boundary_reason = "restored_from_recycle"
    temporary_move = event == "MOVE" and old_path and (
        is_temporary_file(old_path) or is_temporary_file(path)
    )
    if temporary_move:
        # Recheck the visible side of an atomic save, even during debounce.
        # The worker handles a missing source and a replacement at the same path.
        if is_temporary_file(path):
            path = os.path.normpath(old_path)
        event, old_path = "UPSERT", None
    if should_skip_path(path) or is_temporary_file(path):
        return False

    dedupe_key = f"{DEBOUNCE_PREFIX}{event}:{path}"
    # Crossing the recycle boundary must not suppress a rapid restore or delete.
    if not boundary_reason and not r.set(dedupe_key, "1", nx=not temporary_move, ex=DEBOUNCE_SECONDS):
        return False

    payload = {
        "event": event,
        "path": path,
        "source": "filesystem_watcher",
        "ts": utc_now(),
    }
    if old_path:
        payload["old_path"] = os.path.normpath(old_path)
    if boundary_reason:
        payload.update(reason=boundary_reason, scan_root=watch_root_for_path(path))

    r.xadd(STREAM_KEY, payload)
    mark_dirty(path)
    if old_path:
        mark_dirty(old_path)
    r.set(LAST_EVENT_KEY, payload["ts"])
    return True


class CoreEventHandler(FileSystemEventHandler):
    def __init__(self):
        super().__init__()
        self.pending_moves = {}
        self.pending_lock = threading.Lock()

    def flush_pending(self):
        # A missing second notification is not proof of a recycle operation.
        # Request a guarded recheck of the original path after a grace period.
        cutoff = time.monotonic() - 30
        with self.pending_lock:
            expired = [key for key, (_, start) in self.pending_moves.items() if start <= cutoff]
            sources = [self.pending_moves.pop(key)[0] for key in expired]
        for source in sources:
            publish("DELETE", source, boundary_reason="cloud_sync_source_missing")

    def cloud_move(self, source, target):
        # The recursive observer sees two MOVE events via the Synology workdir.
        # Only correlate the exact intermediate path, never a basename.
        with self.pending_lock:
            pending = self.pending_moves.pop(source, None)
            if in_cloud_sync_workdir(target):
                if pending:
                    self.pending_moves[target] = pending
                elif watch_root_for_path(source) and not should_skip_path(source) and not is_temporary_file(source):
                    self.pending_moves[target] = (source, time.monotonic())
                return
        if pending:
            original = pending[0]
            if in_recycle(target):
                publish("MOVE", target, old_path=original)
                return
            if should_skip_path(target) or is_temporary_file(target):
                publish("DELETE", original, boundary_reason="cloud_sync_source_missing")
                return
            if original != target:
                publish("MOVE", target, old_path=original, boundary_reason="cloud_sync_move")
                return
        if watch_root_for_path(target):
            publish("UPSERT", target, boundary_reason="cloud_sync_arrival")

    def on_created(self, event):
        if not event.is_directory:
            publish("UPSERT", event.src_path)

    def on_modified(self, event):
        if not event.is_directory:
            publish("UPSERT", event.src_path)

    def on_closed(self, event):
        if not event.is_directory:
            publish("UPSERT", event.src_path)

    def on_deleted(self, event):
        if not event.is_directory:
            publish("DELETE", event.src_path)
        elif not should_skip_path(event.src_path):
            mark_dirty(event.src_path)

    def on_moved(self, event):
        if not event.is_directory:
            if in_cloud_sync_workdir(event.src_path) or in_cloud_sync_workdir(event.dest_path):
                self.cloud_move(os.path.normpath(event.src_path), os.path.normpath(event.dest_path))
                return
            publish("MOVE", event.dest_path, old_path=event.src_path)
        else:
            for path in (event.src_path, event.dest_path):
                if not should_skip_path(path):
                    mark_dirty(path)


def heartbeat(status):
    timestamp = utc_now()
    r.set(HEARTBEAT_KEY, timestamp, ex=HEARTBEAT_TTL)
    r.set(HEARTBEAT_STATUS_KEY, status, ex=HEARTBEAT_TTL)


def main():
    if not os.path.isdir(SCAN_ROOT):
        raise RuntimeError(f"Watcher root does not exist: {SCAN_ROOT}")

    recovery_roots = schedule_startup_recovery()
    if not recovery_roots:
        raise RuntimeError(f"No valid watcher roots found within {SCAN_ROOT}: {WATCH_ROOTS}")

    heartbeat("recovering")
    observer = Observer()
    handler = CoreEventHandler()
    for root in recovery_roots:
        observer.schedule(handler, root, recursive=True)

    startup_done = threading.Event()

    def startup_heartbeat():
        while not startup_done.wait(10):
            heartbeat("recovering")

    heartbeat_thread = threading.Thread(target=startup_heartbeat, daemon=True)
    heartbeat_thread.start()
    try:
        observer.start()
    finally:
        startup_done.set()
        heartbeat_thread.join(timeout=1)

    logger.info(
        "Realtime watcher started host=%s roots=%s debounce=%ss",
        socket.gethostname(),
        ", ".join(recovery_roots),
        DEBOUNCE_SECONDS,
    )
    logger.info("Startup recovery scheduled for %s roots", len(recovery_roots))

    try:
        while observer.is_alive():
            handler.flush_pending()
            heartbeat("watching")
            time.sleep(min(10, HEARTBEAT_TTL / 3))
    finally:
        heartbeat("stopped")
        observer.stop()
        observer.join()


if __name__ == "__main__":
    main()
