import sys
import types
import unittest
import os
from unittest import mock


if "redis" not in sys.modules:
    redis_stub = types.ModuleType("redis")
    redis_stub.Redis = lambda *args, **kwargs: None
    sys.modules["redis"] = redis_stub

if "watchdog" not in sys.modules:
    watchdog_stub = types.ModuleType("watchdog")
    events_stub = types.ModuleType("watchdog.events")
    observers_stub = types.ModuleType("watchdog.observers")
    events_stub.FileSystemEventHandler = object
    observers_stub.Observer = object
    sys.modules["watchdog"] = watchdog_stub
    sys.modules["watchdog.events"] = events_stub
    sys.modules["watchdog.observers"] = observers_stub

import watcher


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.hashes = {}
        self.events = []

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def get(self, key):
        return self.values.get(key)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hdel(self, key, field):
        self.hashes.get(key, {}).pop(field, None)

    def xadd(self, stream, payload):
        self.events.append((stream, payload))


class WatcherTests(unittest.TestCase):
    source = os.path.normpath("/volume1/data/Persoonlijk/Actief/proef.txt")
    staging = os.path.normpath("/volume1/data/@eaDir/@tmp/cloud-syncd.work.dir/unique.tmp")
    trash = os.path.normpath("/volume1/data/#recycle/Persoonlijk/Actief/proef.txt")

    def move(self, src, dst):
        self.handler.on_moved(types.SimpleNamespace(is_directory=False, src_path=src, dest_path=dst))

    def setUp(self):
        self.handler = watcher.CoreEventHandler()
        self.original_redis = watcher.r
        self.original_root = watcher.SCAN_ROOT
        self.original_watch_roots = watcher.WATCH_ROOTS
        watcher.r = FakeRedis()
        watcher.SCAN_ROOT = os.path.normpath("/volume1")
        watcher.WATCH_ROOTS = (os.path.normpath("/volume1/data"),)

    def tearDown(self):
        watcher.r = self.original_redis
        watcher.SCAN_ROOT = self.original_root
        watcher.WATCH_ROOTS = self.original_watch_roots

    def test_publish_adds_durable_event_and_dirty_root(self):
        self.assertTrue(watcher.publish("UPSERT", "/volume1/data/document.txt"))

        _, payload = watcher.r.events[0]
        self.assertEqual("filesystem_watcher", payload["source"])
        self.assertEqual(os.path.normpath("/volume1/data/document.txt"), payload["path"])
        self.assertNotIn("scan_session_id", payload)
        self.assertIn(
            os.path.normpath("/volume1/data"),
            watcher.r.hashes[watcher.DEFERRED_ROOTS_KEY],
        )

    def test_duplicate_event_is_debounced(self):
        path = "/volume1/data/document.txt"

        self.assertTrue(watcher.publish("UPSERT", path))
        self.assertFalse(watcher.publish("UPSERT", path))
        self.assertEqual(1, len(watcher.r.events))

    def test_move_preserves_old_path_and_marks_both_roots_dirty(self):
        handler = watcher.CoreEventHandler()
        event = mock.Mock(
            is_directory=False,
            src_path="/volume1/homes/old.txt",
            dest_path="/volume1/data/new.txt",
        )

        handler.on_moved(event)

        _, payload = watcher.r.events[0]
        self.assertEqual("MOVE", payload["event"])
        self.assertEqual(os.path.normpath("/volume1/homes/old.txt"), payload["old_path"])
        self.assertEqual(
            {
                os.path.normpath("/volume1/data"),
            },
            set(watcher.r.hashes[watcher.DEFERRED_ROOTS_KEY]),
        )

    def test_ignored_path_is_not_published(self):
        self.assertFalse(watcher.publish("UPSERT", "/volume1/photo/@eaDir/thumb.jpg"))
        self.assertEqual([], watcher.r.events)

    def test_cloud_sync_two_hops_delete_only_the_original(self):
        self.move(self.source, self.staging)
        self.assertEqual([], watcher.r.events)
        self.move(self.staging, self.trash)
        self.move(self.staging, self.trash)
        self.assertEqual(1, len(watcher.r.events))
        job = watcher.r.events[0][1]
        self.assertEqual(("DELETE", self.source, "moved_to_recycle", watcher.WATCH_ROOTS[0]),
                         (job["event"], job["path"], job["reason"], job["scan_root"]))
        self.assertEqual({}, self.handler.pending_moves)
        self.assertNotIn("@eaDir", str(watcher.r.events))
        self.assertNotIn("#recycle", str(watcher.r.events))

    def test_cloud_sync_replacement_and_arrival_do_not_leak_workdir(self):
        self.move(self.staging, self.source)
        self.move(self.source, self.staging)
        self.move(self.staging, self.source)
        self.assertEqual([("UPSERT", self.source)] * 2,
                         [(job["event"], job["path"]) for _, job in watcher.r.events])
        self.assertNotIn("@eaDir", str(watcher.r.events))

    def test_interleaved_cloud_moves_preserve_originals(self):
        other = self.source + ".other"
        second = os.path.join(os.path.dirname(self.staging), "sub", "unique.tmp")
        self.move(self.source, self.staging)
        self.move(other, second)
        self.move(second, self.trash)
        self.move(self.staging, self.source + ".new")
        delete, rename = [job for _, job in watcher.r.events]
        self.assertEqual(("DELETE", other), (delete["event"], delete["path"]))
        self.assertEqual(("MOVE", self.source, self.source + ".new"),
                         (rename["event"], rename["old_path"], rename["path"]))

    def test_cloud_move_timeout_rechecks_once_without_claiming_recycle(self):
        with mock.patch.object(watcher.time, "monotonic", return_value=100):
            self.move(self.source, self.staging)
            self.move(self.staging, self.staging + ".next")
            self.handler.flush_pending()
        self.assertEqual([], watcher.r.events)
        with mock.patch.object(watcher.time, "monotonic", return_value=131):
            self.handler.flush_pending()
            self.handler.flush_pending()
        self.assertEqual(1, len(watcher.r.events))
        job = watcher.r.events[0][1]
        self.assertEqual(("DELETE", self.source, "cloud_sync_source_missing"),
                         (job["event"], job["path"], job["reason"]))

    def test_cloud_internal_and_temporary_sources_never_trigger_delete(self):
        for src in (self.trash, self.source + ".crswap", "/outside/test.pdf"):
            self.move(src, self.staging)
            self.move(self.staging, self.trash)
        self.assertEqual([], watcher.r.events)
        self.assertEqual({}, self.handler.pending_moves)

    def test_recycle_and_restore_use_only_visible_path_even_during_debounce(self):
        source = os.path.normpath("/volume1/data/Persoonlijk/Actief/proef.txt")
        trash = "/volume1/data/#recycle/Persoonlijk/Actief/proef.txt"
        handler = watcher.CoreEventHandler()
        watcher.publish("UPSERT", source)
        for src, dst in [(source, trash), (trash, source), (source, trash)]:
            handler.on_moved(types.SimpleNamespace(is_directory=False, src_path=src, dest_path=dst))
        jobs = [job for _, job in watcher.r.events]
        self.assertEqual(["UPSERT", "DELETE", "UPSERT", "DELETE"], [job["event"] for job in jobs])
        self.assertEqual("moved_to_recycle", jobs[1]["reason"])
        self.assertEqual("restored_from_recycle", jobs[2]["reason"])
        for job in jobs[1:]:
            self.assertEqual(source, job["path"])
            self.assertEqual(watcher.WATCH_ROOTS[0], job["scan_root"])
            self.assertNotIn("old_path", job)
        self.assertNotIn("#recycle", str(watcher.r.hashes))

    def test_recycle_ignores_internal_moves_temporary_files_and_unwatched_sources(self):
        trash = "/volume1/data/#recycle/proef.txt"
        for old in (trash + ".old", "/volume1/data/x.crswap", "/outside/test.txt", "/volume1/data/@eaDir/x"):
            self.assertFalse(watcher.publish("MOVE", trash, old))
        self.assertFalse(watcher.publish("MOVE", "/outside/test.txt", trash))
        self.assertFalse(watcher.publish("DELETE", trash))
        self.assertEqual([], watcher.r.events)

    def test_recycled_directory_only_marks_visible_side_dirty(self):
        event = types.SimpleNamespace(is_directory=True, src_path="/volume1/data/old",
                                      dest_path="/volume1/data/#recycle/old")
        with mock.patch.object(watcher, "mark_dirty") as dirty:
            watcher.CoreEventHandler().on_moved(event)
            dirty.assert_called_once_with(event.src_path)
        self.assertEqual([], watcher.r.events)

    def test_temporary_notifications_leave_no_redis_state(self):
        handler = watcher.CoreEventHandler()
        for name in ("a.pdf.CrSwap", "a.crdownload", "a.TMP", "a.part", "~$report.xlsx"):
            event = mock.Mock(is_directory=False, src_path="/volume1/data/" + name,
                              dest_path="/volume1/data/next.tmp")
            for callback in (handler.on_created, handler.on_modified, handler.on_closed,
                             handler.on_deleted, handler.on_moved):
                callback(event)
        self.assertEqual([], watcher.r.events)
        self.assertEqual({}, watcher.r.values)
        self.assertEqual({}, watcher.r.hashes)

    def test_atomic_save_rechecks_only_visible_name_even_during_debounce(self):
        final = os.path.normpath("/volume1/data/reports.tmp/document.pdf")
        temp = final + ".crswap"
        handler = watcher.CoreEventHandler()
        watcher.publish("UPSERT", final)
        for src, dst in ((final, temp), (temp, final)):
            handler.on_moved(mock.Mock(is_directory=False, src_path=src, dest_path=dst))
        self.assertEqual(3, len(watcher.r.events))
        for _, payload in watcher.r.events:
            self.assertEqual(("UPSERT", final), (payload["event"], payload["path"]))
            self.assertNotIn("old_path", payload)

    def test_startup_schedules_each_allowed_root_for_recovery(self):
        watcher.WATCH_ROOTS = (
            os.path.join(watcher.SCAN_ROOT, "data"),
            os.path.join(watcher.SCAN_ROOT, "homes"),
            os.path.join(watcher.SCAN_ROOT, ".hidden"),
            os.path.normpath("/outside"),
        )

        with (
            mock.patch.object(
                watcher.os.path,
                "isdir",
                return_value=True,
            ),
        ):
            roots = watcher.schedule_startup_recovery()

        self.assertEqual(
            {
                os.path.join(watcher.SCAN_ROOT, "data"),
                os.path.join(watcher.SCAN_ROOT, "homes"),
            },
            set(roots),
        )
        self.assertEqual(2, watcher.r.values[watcher.RECOVERY_ROOTS_KEY])

    def test_event_scope_is_one_level_above_changed_directory(self):
        scope, reason = watcher.scope_for_path(
            "/volume1/data/Persoonlijk/Actief/Werk/Sollicitaties/cv.pdf",
            {"dirty_parent_levels": 1, "dirty_min_depth": 3},
        )
        self.assertEqual(os.path.normpath("/volume1/data/Persoonlijk/Actief/Werk"), scope)
        self.assertIsNone(reason)

    def test_broad_event_is_deferred(self):
        watcher.mark_dirty("/volume1/data/file.pdf")
        self.assertEqual({}, watcher.r.hashes.get(watcher.DIRTY_ROOTS_KEY, {}))
        self.assertIn(os.path.normpath("/volume1/data"), watcher.r.hashes[watcher.DEFERRED_ROOTS_KEY])


if __name__ == "__main__":
    unittest.main()
