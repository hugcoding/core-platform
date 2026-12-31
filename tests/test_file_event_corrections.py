import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


class FileEventCorrectionMigrationTests(unittest.TestCase):
    def test_corrections_are_append_only_and_effective_view_excludes_them(self):
        sql = (ROOT / "database/migrations/20260822_add_file_event_corrections.sql").read_text()
        self.assertIn("file_event_corrections", sql)
        self.assertIn("append-only", sql)
        self.assertIn("invalidated_as_non_material", sql)
        self.assertIn("CREATE OR REPLACE VIEW public.v_file_events_effective", sql)
        self.assertNotIn("DELETE FROM public.file_events", sql)

    def test_rollback_restores_original_effective_view(self):
        sql = (ROOT / "database/migrations/rollback/20260822_add_file_event_corrections.sql").read_text()
        self.assertIn("event_status <> 'invalidated'", sql)
        self.assertIn("DROP TABLE IF EXISTS public.file_event_corrections", sql)

    def test_duplicate_delete_correction_is_append_only_and_reversible(self):
        migration = (ROOT / "database/migrations/20260823_add_duplicate_delete_corrections.sql").read_text()
        rollback = (ROOT / "database/migrations/rollback/20260823_add_duplicate_delete_corrections.sql").read_text()
        self.assertIn("'duplicate_observation'", migration)
        self.assertIn("CREATE OR REPLACE VIEW public.v_file_events_effective", migration)
        self.assertNotIn("DELETE FROM public.file_events", migration)
        self.assertNotIn("UPDATE public.file_events", migration)
        self.assertIn("duplicate-observation evidence is preserved but inactive", rollback)


class FileEventCorrectionRuntimeTests(unittest.TestCase):
    def test_pending_candidates_supports_cli_and_dashboard_cursors(self):
        from unittest.mock import Mock
        from core.integrity.event_audit import CANDIDATES, pending_candidates
        cur = Mock()
        for result in [(None,), {"relation": None}]:
            cur.fetchone.return_value = result
            self.assertEqual(pending_candidates(cur), CANDIDATES)
        for result in [("assessments",), {"relation": "assessments"}]:
            cur.fetchone.return_value = result
            self.assertIn("a.file_event_id=e.id", pending_candidates(cur))

    def test_category_panel_before_and_after_migration(self):
        from unittest.mock import Mock
        from core.integrity.event_audit import categories
        cur = Mock()
        cur.fetchone.return_value = (None,)
        self.assertIsNone(categories(cur))
        cur.fetchone.return_value = ("v_file_events_categorized",)
        cur.fetchall.return_value = [("index_management", "MODIFIED", "hash_backfill", 8, 8)]
        self.assertEqual(categories(cur), [dict(category="index_management", event="MODIFIED",
                                                source="hash_backfill", count=8, effective=8)])

    def test_maintenance_applies_only_positive_evidence(self):
        from datetime import datetime
        import runpy
        from unittest.mock import MagicMock, patch
        db = MagicMock()
        conn = db.connect.return_value
        cursor = conn.cursor.return_value
        cursor.rowcount = 1
        cursor.fetchall.return_value = [
            dict(rule=r, created_at=datetime.now(), source="polling_scanner", file_event_id=i)
            for i, r in enumerate(("watcher_delay", "backfill", "scanner_delay", "equal_sha256"))]
        with (patch.dict("sys.modules", {"psycopg2": db, "psycopg2.extras": db.extras}),
              patch.dict("os.environ", DB_PORT="5432"), patch("builtins.print")):
            main = runpy.run_path(str(ROOT / "tools/runtime/file_event_corrections.py"))["main"]
            main(["--kind", "maintenance", "--dry-run"])
            conn.rollback.assert_called_once()
            self.assertEqual(2, cursor.execute.call_count)
            with self.assertRaises(SystemExit):
                main(["--kind", "maintenance", "--apply"])
            main(["--kind", "maintenance", "--apply", "--confirm", "INVALIDATE_VERIFIED_MAINTENANCE"])
            conn.commit.assert_called_once()
            self.assertEqual(5, cursor.execute.call_count)
            sql, params = cursor.execute.call_args.args
            self.assertIn("ON CONFLICT", sql)
            self.assertEqual(3, params[0])

    def test_apply_requires_explicit_confirmation_and_never_changes_files(self):
        source = (ROOT / "tools/runtime/file_event_corrections.py").read_text()
        self.assertIn("INVALIDATE_NON_MATERIAL_WATCHER_EVENTS", source)
        from core.integrity.event_audit import CANDIDATES
        self.assertIn("WHERE source='filesystem_watcher'", source)
        self.assertIn("interval '5 minutes'", CANDIDATES)
        self.assertIn("public.v_file_events_effective", CANDIDATES)
        self.assertIn('if row["rule"] != "equal_sha256":', source)
        self.assertIn('"file_mutations": False', source)
        self.assertNotIn("DELETE FROM", source)

    def test_operational_consumers_use_effective_history(self):
        dashboard = (ROOT / "dashboard/app.py").read_text()
        identity = (ROOT / "core/integrity/file_identity.py").read_text()
        personal = (ROOT / "tools/runtime/personal_migration_executor.py").read_text()
        duplicates = (ROOT / "tools/runtime/duplicate_cleanup_executor.py").read_text()

        self.assertIn("FROM v_file_events_effective", dashboard)
        self.assertEqual(2, identity.count("FROM v_file_events_effective"))
        self.assertIn("FROM public.v_file_events_effective", personal)
        self.assertIn("FROM public.v_file_events_effective", duplicates)

    def test_raw_history_is_reserved_for_writes_audit_and_correction_selection(self):
        dashboard = (ROOT / "dashboard/app.py").read_text()
        identity = (ROOT / "core/integrity/file_identity.py").read_text()

        self.assertNotIn("FROM file_events ", dashboard)
        self.assertNotIn("FROM file_events ", identity)

    def test_duplicate_delete_tool_requires_exact_sources_and_no_state_change(self):
        source = (ROOT / "tools/runtime/file_event_corrections.py").read_text()
        cli = (ROOT / "tools/runtime/core").read_text()
        self.assertIn("INVALIDATE_DUPLICATE_DELETE_OBSERVATIONS", source)
        self.assertIn("scanner.source = 'polling_scanner'", source)
        self.assertIn("candidate.source = 'filesystem_watcher'", source)
        for event_type in ("RESTORED", "CREATED", "MOVED", "RENAMED"):
            self.assertIn("'" + event_type + "'", source)
        self.assertIn("correct-duplicate-deletes", cli)
        self.assertIn('"original_events_deleted": False', source)


if __name__ == "__main__":
    unittest.main()
