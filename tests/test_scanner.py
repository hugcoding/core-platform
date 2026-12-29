import os
import sys
import types
import unittest
from unittest import mock


if "redis" not in sys.modules:
    redis_stub = types.ModuleType("redis")
    redis_stub.Redis = lambda *args, **kwargs: None
    sys.modules["redis"] = redis_stub

if "psycopg2" not in sys.modules:
    psycopg2_stub = types.ModuleType("psycopg2")
    psycopg2_stub.connect = lambda *args, **kwargs: None
    sys.modules["psycopg2"] = psycopg2_stub

import scanner


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.events = []

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, **kwargs):
        self.values[key] = value
        return True

    def delete(self, key):
        self.values.pop(key, None)

    def hgetall(self, key):
        return dict(self.values.get(key, {}))

    def hdel(self, key, field):
        self.values.get(key, {}).pop(field, None)

    def eval(self, script, numkeys, key, field, expected):
        values = self.values.get(key, {})
        if values.get(field) != expected:
            return 0
        values.pop(field, None)
        return 1

    def scan_iter(self, match=None, count=None):
        prefix = match[:-1] if match and match.endswith("*") else match
        return iter([key for key in list(self.values) if not prefix or key.startswith(prefix)])

    def xadd(self, stream, data):
        self.events.append((stream, data))

    def pipeline(self, transaction=False):
        return self

    def execute(self):
        return []


class IndexSnapshotTests(unittest.TestCase):
    def test_snapshot_uses_delimited_prefixes_and_active_rows(self):
        with mock.patch.object(scanner, "get_db") as db:
            cursor = db.return_value.cursor.return_value.__enter__.return_value
            cursor.__iter__.return_value = [("/data/a.txt", 1, 2, 3, 4)]
            self.assertEqual({"/data/a.txt": (1, 2, 3, 4)},
                             scanner.load_active_index(["/data/", "/backup_a%"]))
            query, params = cursor.execute.call_args.args
            self.assertIn("deleted_at IS NULL", query)
            self.assertEqual(2, query.count("starts_with(path, %s)"))
            self.assertEqual(("/data/", "/backup_a%/"), params)


class ScannerStateTests(unittest.TestCase):
    def setUp(self):
        self.index = self.enterContext(mock.patch.object(scanner, "load_active_index", return_value={}))
        self.original_redis = scanner.r
        self.original_threshold = scanner.MISSING_SCAN_THRESHOLD
        self.original_roots = scanner.SCAN_ROOTS
        scanner.r = FakeRedis()
        scanner.MISSING_SCAN_THRESHOLD = 2

    def tearDown(self):
        scanner.r = self.original_redis
        scanner.MISSING_SCAN_THRESHOLD = self.original_threshold
        scanner.SCAN_ROOTS = self.original_roots

    def test_full_scan_repairs_index_despite_cache_then_only_refreshes_cache(self):
        root = "/volume1/data"
        path = os.path.join(root, "example.txt")
        key = scanner.SIGNATURE_PREFIX + path
        scanner.changed(path, "1:2:3", "previous")
        with (
            mock.patch.object(scanner.os, "walk", return_value=[(root, [], ["example.txt"])]),
            mock.patch.object(scanner.os.path, "isdir", return_value=True),
            mock.patch.object(scanner.os, "stat", return_value=types.SimpleNamespace(
                st_size=2, st_mtime=1, st_ino=3, st_dev=4)),
            mock.patch.object(scanner, "session_call") as session,
        ):
            for name, row, count in [
                ("gap", None, 1), ("stale", (2, 1, 3, 5), 1),
                ("cold", (2, 1, 3, 4), 0), ("repeat", (2, 1, 3, 4), 0),
            ]:
                self.index.return_value = {path: row} if row else {}
                if name == "cold":
                    scanner.r.delete(key)
                self.assertEqual((1, count, 0, 0), scanner._scan_roots(
                    [root], name, "session", full_sweep=True))
                self.assertEqual(("1:2:3", name, 0), scanner.parse_file_state(scanner.r.get(key)))
                session.assert_any_call("SELECT increment_jobs_enqueued(%s, %s)", ("session", count))
                report = scanner.json.loads(scanner.r.get("scanner:reconciliation:session"))
                self.assertEqual((name == "gap", name == "stale", name == "cold"),
                                 (report["new"], report["changed"], report["cache_only"]))
        self.assertEqual(["UPSERT", "UPSERT"], [job["event"] for _, job in scanner.r.events])

    def test_missing_database_path_without_signature_and_cache_only_orphan(self):
        root = "/volume1/data"
        path = root + "/missing.txt"
        self.index.return_value = {path: (), root + "/import/finance/private.xml": (),
                                   root + "/draft.crswap": ()}
        scanner.changed(root + "/orphan.txt", "sig", "old")
        with (
            mock.patch.object(scanner.os, "walk", return_value=[]),
            mock.patch.object(scanner.os.path, "isdir", return_value=True),
        ):
            self.assertEqual((0, 0, 1, 0), scanner._scan_roots([root], "one", None, full_sweep=True))
            self.assertIsNone(scanner.r.get(scanner.SIGNATURE_PREFIX + root + "/orphan.txt"))
            with mock.patch.object(scanner, "session_call"):
                self.assertEqual((0, 0, 1, 1), scanner._scan_roots([root], "two", "two", full_sweep=True))
            report = scanner.json.loads(scanner.r.get("scanner:reconciliation:two"))
            self.assertEqual((1, 1), (report["absent"], report["deletes"]))
        self.assertEqual([("DELETE", path, root)], [
            (job["event"], job["path"], job["scan_root"]) for _, job in scanner.r.events])

    def test_snapshot_failure_aborts_before_cache_changes(self):
        self.index.side_effect = RuntimeError("offline")
        with self.assertRaises(RuntimeError):
            scanner._scan_roots(["/volume1/data"], "scan", None, full_sweep=True)
        self.assertFalse(scanner.r.values)
        self.assertFalse(scanner.r.events)

    def test_unavailable_root_blocks_missing_reconciliation(self):
        self.index.return_value = {"/volume1/data/missing.txt": ()}
        with (
            mock.patch.object(scanner.os, "walk", return_value=[]),
            mock.patch.object(scanner.os.path, "isdir", return_value=False),
            self.assertRaises(OSError),
        ):
            scanner._scan_roots(["/volume1/data"], "scan", None, full_sweep=True)
        self.assertFalse(scanner.r.events)
        self.assertNotIn(scanner.LAST_FULL_SCAN_KEY, scanner.r.values)

    def test_unchanged_file_is_marked_seen_without_new_event(self):
        path = "/volume1/share/file.txt"

        self.assertTrue(scanner.changed(path, "10:20:30", "scan-1"))
        self.assertFalse(scanner.changed(path, "10:20:30", "scan-2"))

        state = scanner.parse_file_state(scanner.r.get(scanner.SIGNATURE_PREFIX + path))
        self.assertEqual(("10:20:30", "scan-2", 0), state)

    def test_missing_file_is_deleted_only_after_threshold(self):
        path = "/volume1/share/old-name.txt"
        key = scanner.SIGNATURE_PREFIX + path
        scanner.r.set(key, scanner.encode_file_state("10:20:30", "scan-1"))

        checked, deleted = scanner.reconcile_missing("scan-2", unseen={path})
        self.assertEqual((1, 0), (checked, deleted))
        self.assertEqual([], scanner.r.events)

        checked, deleted = scanner.reconcile_missing("scan-3", unseen={path})
        self.assertEqual((1, 1), (checked, deleted))
        self.assertNotIn(key, scanner.r.values)
        self.assertEqual("DELETE", scanner.r.events[0][1]["event"])
        self.assertEqual(path, scanner.r.events[0][1]["path"])

    def test_delete_event_carries_scan_session(self):
        path = "/volume1/share/old.txt"
        scanner.r.set(
            scanner.SIGNATURE_PREFIX + path,
            scanner.encode_file_state("10:20:30", "scan-1", missing_scans=1),
        )

        scanner.reconcile_missing("scan-2", unseen={path}, session_id="session-7")

        self.assertEqual("session-7", scanner.r.events[0][1]["scan_session_id"])

    def test_seen_file_is_not_reconciled_as_missing(self):
        path = "/volume1/share/current.txt"
        scanner.changed(path, "10:20:30", "scan-current")

        checked, deleted = scanner.reconcile_missing("scan-current", unseen={path})

        self.assertEqual((0, 0), (checked, deleted))
        self.assertEqual([], scanner.r.events)

    def test_interval_update_preserves_full_id_but_resets_absence(self):
        path = "/volume1/share/file.txt"
        key = scanner.SIGNATURE_PREFIX + path
        scanner.r.set(key, scanner.encode_file_state("old", "full-1", missing_scans=1))

        self.assertTrue(scanner.changed(path, "new", "interval-9", full_sweep=False))

        self.assertEqual(("new", "full-1", 0), scanner.parse_file_state(scanner.r.get(key)))

    def test_interval_scan_never_reconciles_missing_files(self):
        path = "/volume1/share/missing.txt"
        key = scanner.SIGNATURE_PREFIX + path
        scanner.r.set(key, scanner.encode_file_state("sig", "full-1", missing_scans=1))

        result = scanner._scan_roots([], "interval-1", None, full_sweep=False)

        self.assertEqual((0, 0, 0, 0), result)
        self.assertIn(key, scanner.r.values)
        self.assertEqual([], scanner.r.events)

    def test_temporary_files_are_not_counted_cached_or_published(self):
        root = os.path.normpath("/volume1/data")
        folder = os.path.join(root, "reports.tmp")
        names = ["a.pdf.CrSwap", "a.crdownload", "a.TMP", "a.part", "~$report.xlsx",
                 "report.pdf", "draft.tmp.pdf"]

        def walk(*args, **kwargs):
            dirs = ["reports.tmp"]
            yield root, dirs, []
            if dirs:
                yield folder, [], names

        with (
            mock.patch.object(scanner.os, "walk", side_effect=walk),
            mock.patch.object(scanner.os.path, "isdir", return_value=True),
            mock.patch.object(scanner.os, "stat", return_value=types.SimpleNamespace(
                st_mtime=1, st_size=2, st_ino=3, st_dev=4,
            )),
        ):
            for full in (True, False):
                with self.subTest(full=full):
                    scanner.r = FakeRedis()
                    result = scanner._scan_roots([root], "scan", None, full_sweep=full)
                    self.assertEqual((2, 2, 0, 0), result)
                    expected = {os.path.join(folder, name) for name in ("report.pdf", "draft.tmp.pdf")}
                    self.assertEqual(expected, {event["path"] for _, event in scanner.r.events})
                    self.assertEqual({scanner.SIGNATURE_PREFIX + path for path in expected},
                                     set(scanner.r.scan_iter(scanner.SIGNATURE_PREFIX + "*")))

    def test_legacy_temporary_signature_expires_without_delete_event(self):
        key = scanner.SIGNATURE_PREFIX + "/volume1/data/report.pdf.crswap"
        scanner.r.set(key, scanner.encode_file_state("sig", "previous", missing_scans=1))
        self.assertEqual((0, 0), scanner.reconcile_missing("new", unseen=set()))
        self.assertNotIn(key, scanner.r.values)
        self.assertEqual([], scanner.r.events)

    def test_interval_roots_rotate_persistently(self):
        roots = ["/volume1/a", "/volume1/b"]

        self.assertEqual("/volume1/a", scanner.select_interval_root(roots))
        self.assertEqual("/volume1/b", scanner.select_interval_root(roots))
        self.assertEqual("/volume1/a", scanner.select_interval_root(roots))

    def test_dirty_root_takes_priority_and_is_removed_after_success(self):
        scanner.r.values[scanner.DIRTY_ROOTS_KEY] = {
            "/volume1/b": "2026-07-26T10:00:00+00:00",
        }

        with (
            mock.patch.object(scanner, "discover_roots", return_value=["/volume1/a", "/volume1/b"]),
            mock.patch.object(scanner, "run_scan", return_value=(1, 1, 0, 0)) as run_scan,
        ):
            result = scanner.scan_interval_once()

        self.assertEqual((1, 1, 0, 0), result)
        run_scan.assert_called_once_with(
            "interval",
            ["/volume1/b"],
            full_sweep=False,
        )
        self.assertEqual({}, scanner.r.values[scanner.DIRTY_ROOTS_KEY])

    def test_failed_dirty_root_scan_keeps_recovery_marker(self):
        scanner.r.values[scanner.DIRTY_ROOTS_KEY] = {
            "/volume1/b": "2026-07-26T10:00:00+00:00",
        }

        with (
            mock.patch.object(scanner, "discover_roots", return_value=["/volume1/b"]),
            mock.patch.object(scanner, "run_scan", side_effect=OSError("mount unavailable")),
        ):
            with self.assertRaises(OSError):
                scanner.scan_interval_once()

        self.assertIn("/volume1/b", scanner.r.values[scanner.DIRTY_ROOTS_KEY])

    def test_dirty_marker_changed_during_scan_is_not_removed(self):
        scanner.r.values[scanner.DIRTY_ROOTS_KEY] = {
            "/volume1/b": "old-marker",
        }

        def run_scan(*args, **kwargs):
            scanner.r.values[scanner.DIRTY_ROOTS_KEY]["/volume1/b"] = "new-marker"
            return 1, 1, 0, 0

        with (
            mock.patch.object(scanner, "discover_roots", return_value=["/volume1/b"]),
            mock.patch.object(scanner, "run_scan", side_effect=run_scan),
        ):
            scanner.scan_interval_once()

        self.assertEqual(
            "new-marker",
            scanner.r.values[scanner.DIRTY_ROOTS_KEY]["/volume1/b"],
        )

    def test_scoped_reconciliation_does_not_delete_outside_root(self):
        inside = "/volume1/data/missing.txt"
        outside = "/volume1/homes/keep.txt"
        scanner.r.set(
            scanner.SIGNATURE_PREFIX + inside,
            scanner.encode_file_state("sig", "older"),
        )
        scanner.r.set(
            scanner.SIGNATURE_PREFIX + outside,
            scanner.encode_file_state("sig", "older"),
        )

        checked, deleted = scanner.reconcile_missing(
            "current",
            unseen={inside, outside},
            root_scope="/volume1/data",
            threshold=1,
        )

        self.assertEqual((1, 1), (checked, deleted))
        self.assertEqual(inside, scanner.r.events[0][1]["path"])
        self.assertIn(scanner.SIGNATURE_PREFIX + outside, scanner.r.values)

    def test_manual_full_request_is_consumed_once(self):
        scanner.r.set(scanner.FULL_SCAN_REQUEST_KEY, "2026-07-21T17:00:00Z")

        self.assertTrue(scanner.consume_full_scan_request())
        self.assertFalse(scanner.consume_full_scan_request())

    def test_wait_is_interrupted_by_manual_full_request(self):
        scanner.r.set(scanner.FULL_SCAN_REQUEST_KEY, "now")

        with mock.patch.object(scanner.time, "sleep") as sleep:
            scanner.wait_for_next_scan(600)

        sleep.assert_not_called()

    def test_hash_backfill_request_is_consumed_once(self):
        source = "/volume1/backup/Documents"
        scanner.r.set(scanner.HASH_BACKFILL_REQUEST_KEY, source)

        self.assertEqual(source, scanner.consume_hash_backfill_request())
        self.assertIsNone(scanner.consume_hash_backfill_request())

    def test_hash_backfill_enqueues_only_paths_returned_by_database(self):
        cursor = mock.MagicMock()
        cursor.fetchall.return_value = [
            ("/volume1/backup/Documents/a.pdf",),
            ("/volume1/backup/Documents/b.docx",),
            ("/volume1/backup/Documents/~$b.docx",),
        ]
        connection = mock.MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        cursor.fetchone.return_value = ("session-backfill",)
        with mock.patch.object(scanner, "get_db", return_value=connection):
            count = scanner.run_hash_backfill("/volume1/backup/Documents")

        self.assertEqual(2, count)
        self.assertEqual(2, len(scanner.r.events))
        self.assertTrue(all(event[1]["source"] == "hash_backfill" for event in scanner.r.events))
        self.assertTrue(all(event[1]["scan_session_id"] == "session-backfill" for event in scanner.r.events))
        self.assertEqual(["1","2"], [event[1]["backfill_job"] for event in scanner.r.events])
        calls = cursor.execute.call_args_list
        self.assertEqual(("/volume1/backup/Documents",), calls[0].args[1])
        self.assertEqual(("session-backfill",2), calls[-1].args[1])
        query, params = calls[1].args
        self.assertIn("content_sha256 IS NULL", query)
        self.assertEqual("/volume1/backup/Documents", params[1])

    def test_hash_backfill_selection_and_partial_enqueue_failures(self):
        for phase in ("selection_failed", "enqueue_failed"):
            with self.subTest(phase=phase), mock.patch.object(scanner,"get_db") as db:
                cur = db.return_value.cursor.return_value.__enter__.return_value
                cur.fetchone.return_value = ("sid",)
                cur.fetchall.return_value = [("/volume1/A/a.txt",),("/volume1/A/b.txt",)]
                if phase == "selection_failed":
                    cur.fetchall.side_effect = RuntimeError("selection")
                with mock.patch.object(scanner.r,"xadd",side_effect=["1-0",RuntimeError("queue")]):
                    with self.assertRaises(RuntimeError):
                        scanner.run_hash_backfill("/volume1/A")
                self.assertEqual(("sid",int(phase=="enqueue_failed"),phase),cur.execute.call_args.args[1])

    def test_scan_once_registers_a_full_session(self):
        calls = []

        def session_call(query, params=(), fetch=False):
            calls.append((query, params, fetch))
            return "session-1" if "create_scan_session" in query else None

        with (
            mock.patch.object(scanner, "discover_roots", return_value=["/volume1/share"]),
            mock.patch.object(scanner, "session_call", side_effect=session_call),
            mock.patch.object(scanner, "_scan_roots", return_value=(0, 0, 0, 0)),
        ):
            scanner.scan_once()

        self.assertEqual(("full",), calls[0][1])

    def test_full_scan_without_roots_aborts_before_reconciliation(self):
        with mock.patch.object(scanner, "discover_roots", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "no scan roots"):
                scanner.scan_once()

    def test_configured_scan_roots_form_an_allowlist(self):
        scanner.SCAN_ROOTS = (
            "/volume1/backup/NITRO/D/data/hugo/Documents",
            "/volume1/data",
        )
        with mock.patch.object(scanner.os.path, "isdir", return_value=True):
            roots = scanner.discover_roots()

        self.assertEqual(
            [
                "/volume1/backup/NITRO/D/data/hugo/Documents",
                "/volume1/data",
            ],
            roots,
        )

    def test_full_reconciliation_is_scoped_to_scanned_roots(self):
        calls = []
        with (
            mock.patch.object(scanner.os.path, "isdir", return_value=True),
            mock.patch.object(scanner.os, "walk", return_value=[]),
            mock.patch.object(
                scanner,
                "reconcile_missing",
                side_effect=lambda *args, **kwargs: calls.append(kwargs["root_scope"]) or (0, 0),
            ),
        ):
            scanner._scan_roots(
                ["/volume1/data", "/volume1/backup/Documents"],
                "scan",
                None,
                full_sweep=True,
            )

        self.assertEqual(
            ["/volume1/data", "/volume1/backup/Documents"],
            calls,
        )

    def test_failed_full_walk_does_not_reconcile(self):
        path = "/volume1/share/missing.txt"
        key = scanner.SIGNATURE_PREFIX + path
        scanner.r.set(key, scanner.encode_file_state("sig", "full-1", missing_scans=1))

        with mock.patch.object(scanner.os, "walk", side_effect=OSError("mount failed")):
            with self.assertRaises(OSError):
                scanner._scan_roots(["/volume1/share"], "full-2", None, full_sweep=True)

        self.assertIn(key, scanner.r.values)
        self.assertEqual([], scanner.r.events)

    def test_daily_full_scan_only_runs_inside_window(self):
        settings = scanner.default_runtime_settings()
        inside = scanner.datetime(2026, 9, 21, 0, 35, tzinfo=scanner.timezone.utc)
        daytime = scanner.datetime(2026, 9, 21, 10, 0, tzinfo=scanner.timezone.utc)
        self.assertTrue(scanner.scheduled_full_scan_due(inside, settings))
        self.assertFalse(scanner.scheduled_full_scan_due(daytime, settings))

    def test_dirty_scope_waits_for_settle_period(self):
        scanner.r.values[scanner.DIRTY_ROOTS_KEY] = {
            "/volume1/data/Persoonlijk/Actief/Werk": "2026-09-21T10:00:00+00:00",
        }
        root, _ = scanner.select_dirty_root(
            ["/volume1/data"], settle_seconds=60,
            now=scanner.datetime(2026, 9, 21, 10, 0, 30, tzinfo=scanner.timezone.utc),
        )
        self.assertIsNone(root)

    def test_unsettled_scope_does_not_fall_back_to_polling(self):
        scanner.r.values[scanner.DIRTY_ROOTS_KEY] = {
            "/volume1/data/Persoonlijk/Actief/Werk": scanner.utc_now(),
        }
        with (
            mock.patch.object(scanner, "discover_roots", return_value=["/volume1/data"]),
            mock.patch.object(scanner, "run_scan") as run_scan,
        ):
            result = scanner.scan_interval_once(scanner.default_runtime_settings())
        self.assertIsNone(result)
        run_scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
