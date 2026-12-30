import importlib
import sys
import tempfile
import types
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).parents[1]


class DashboardWorksetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class FakeFastAPI:
            def __init__(self, *args, **kwargs):
                pass

            def include_router(self, *args, **kwargs):
                pass

            def middleware(self, *args, **kwargs):
                return lambda function: function

            def mount(self, *args, **kwargs):
                pass

            def get(self, *args, **kwargs):
                return lambda function: function

            def put(self, *args, **kwargs):
                return lambda function: function

            def post(self, *args, **kwargs):
                return lambda function: function

        class FakeHTTPException(RuntimeError):
            def __init__(self, status_code, detail):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        fastapi = types.ModuleType("fastapi")
        fastapi.FastAPI = FakeFastAPI
        fastapi.HTTPException = FakeHTTPException
        fastapi.Query = lambda default, **kwargs: default
        fastapi.Body = lambda default, **kwargs: default
        responses = types.ModuleType("fastapi.responses")
        responses.FileResponse = lambda path: path
        responses.RedirectResponse = lambda path, status_code=307: (path, status_code)
        responses.Response = lambda **kwargs: kwargs
        staticfiles = types.ModuleType("fastapi.staticfiles")
        staticfiles.StaticFiles = lambda **kwargs: kwargs
        modules = {
            "psycopg2": mock.MagicMock(), "redis": mock.MagicMock(),
            "dashboard.finance": types.SimpleNamespace(router=object(), finance_boundary=mock.Mock()),
            "fastapi": fastapi, "fastapi.responses": responses,
            "fastapi.staticfiles": staticfiles,
        }
        with mock.patch.dict(sys.modules, modules):
            cls.dashboard = importlib.import_module("dashboard.app")

    def test_reconciliation_counts_require_matching_finished_session(self):
        client = mock.Mock()
        scan = dict(id="abc", status="finished", files_discovered=4, jobs_enqueued=2)
        report = dict(discovered=4, new=1, changed=0, cache_only=1, evicted=0,
                      absent=2, deletes=1, unverified=0)
        client.get.return_value = self.dashboard.json.dumps(dict(report, path="private"))
        self.assertEqual(report, self.dashboard.reconciliation_counts(client, scan))
        client.get.assert_called_once_with("scanner:reconciliation:abc")
        for invalid in [None, "bad", "{}", self.dashboard.json.dumps(dict(report, new=0))]:
            client.get.return_value = invalid
            self.assertIsNone(self.dashboard.reconciliation_counts(client, scan))
        client.reset_mock()
        self.assertIsNone(self.dashboard.reconciliation_counts(client, dict(scan, status="failed")))
        client.get.assert_not_called()

    def test_overview_keeps_full_scans_after_eight_interval_scans(self):
        app = self.dashboard
        client = mock.Mock()
        client.type.return_value = "none"
        client.xinfo_groups.return_value = [dict(name="metadata_group", pending=0, lag=0)]
        client.get.return_value = None
        with (
            mock.patch.object(app, "db_connect") as connect,
            mock.patch.object(app, "redis_connect", return_value=client),
            mock.patch.object(app, "query_one", return_value={"available": False}),
            mock.patch.object(app, "query_all", return_value=[
                dict(id="latest", status="running"), dict(id="previous", status="finished"),
            ]) as full,
            mock.patch.object(app, "heartbeat_service", return_value={"state": "healthy"}),
            mock.patch.object(app, "host_metrics", return_value={}),
            mock.patch.object(app, "latest_classifier_progress", return_value={}),
        ):
            cur = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.description = [types.SimpleNamespace(name="type")]
            cur.fetchall.return_value = [("interval",)] * 8
            payload = app.overview()
        self.assertEqual([], payload["errors"])
        self.assertIn("WHERE type = 'full' ORDER BY started_at DESC LIMIT 2", full.call_args.args[1])
        self.assertEqual("interval", payload["latest_scan"]["type"])
        self.assertEqual(["latest", "previous"], [s["id"] for s in payload["full_scans"]])
        client.get.assert_called_once_with("scanner:reconciliation:previous")

    def test_metadata_backlog_excludes_acknowledged_history(self):
        client = mock.Mock()
        client.xinfo_groups.return_value = [dict(name="metadata_group", pending=3, lag=7)]
        self.assertEqual(10, self.dashboard.metadata_backlog(client, "scan_stream"))
        client.xinfo_groups.return_value[0]["lag"] = None
        self.assertIsNone(self.dashboard.metadata_backlog(client, "scan_stream"))

    def test_dashboard_connection_disables_jit_without_changing_transaction_mode(self):
        with mock.patch.object(self.dashboard.psycopg2, "connect") as connect:
            connection = self.dashboard.db_connect()
        self.assertIs(connection, connect.return_value)
        self.assertEqual("-c jit=off", connect.call_args.kwargs["options"])
        self.assertEqual(3, connect.call_args.kwargs["connect_timeout"])
        connection.set_session.assert_not_called()
        connection.cursor.assert_not_called()

    def test_workset_benchmark_is_read_only_and_cleans_up(self):
        with mock.patch.dict(sys.modules, {"dashboard": types.SimpleNamespace(app=self.dashboard)}):
            from tools.runtime import benchmark_workset_reads as benchmark
        connection = mock.MagicMock()
        def response(**kwargs):
            benchmark.app.query_all(connection, "SELECT w.content_group_id, latest_review_id")
            return {"filtered_total": 1, "documents": [{"file_id": 1}]}
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), \
             mock.patch.object(self.dashboard, "query_all", return_value=[{"file_id": 1}]), \
             mock.patch.object(self.dashboard, "workset", side_effect=response), \
             mock.patch("builtins.print"):
            self.assertEqual(0, benchmark.main())
        connection.set_session.assert_called_once_with(readonly=True, isolation_level="REPEATABLE READ")
        connection.rollback.assert_called_once()
        connection.close.assert_called_once()
        connection.commit.assert_not_called()

    def test_workset_benchmark_rejects_different_results(self):
        with mock.patch.dict(sys.modules, {"dashboard": types.SimpleNamespace(app=self.dashboard)}):
            from tools.runtime import benchmark_workset_reads as benchmark
        connection = mock.MagicMock()
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), \
             mock.patch.object(self.dashboard, "workset", side_effect=[
                 {"filtered_total": 1, "documents": [{"file_id": 1}]},
                 {"filtered_total": 1, "documents": [{"file_id": 2}]},
             ]), mock.patch("builtins.print"):
            self.assertEqual(1, benchmark.main())
        connection.rollback.assert_called_once()
        connection.close.assert_called_once()

    def test_queue_inventory_is_shared_and_keeps_leaders_beyond_window(self):
        exact = {"file_id": 2, "leader_file_id": 900, "leader_path": "/volume1/data/old.pdf"}
        primary = {"file_id": 1, "queue_rank": 1, "effective_lifecycle": "active",
                   "target_path_basis": "human_review",
                   "target_path": "/volume1/data/Persoonlijk/Actief/Test/1.pdf",
                   "content_group_id": "g", "deletion_nomination_id": None}
        leader = {**primary, "file_id": 900, "queue_rank": 501,
                  "target_path": "/volume1/data/Persoonlijk/Actief/Test/900.pdf"}
        with mock.patch.object(self.dashboard, "query_one", side_effect=[{"available": True}, {"available": False}]), \
             mock.patch.object(self.dashboard, "query_all", side_effect=[[exact], [primary, leader], [], [], []]) as query, \
             mock.patch.object(self.dashboard, "complete_directory_target", side_effect=lambda row: row), \
             mock.patch.object(self.dashboard, "ensure_taxonomy_subdirectory_target", side_effect=lambda row: row), \
             mock.patch.object(self.dashboard, "exclude_already_controlled", side_effect=lambda rows, controlled: rows), \
             mock.patch.object(self.dashboard, "partition_candidates", side_effect=lambda rows: (rows, [])), \
             mock.patch.object(self.dashboard, "check_source_availability", side_effect=lambda rows: (rows, [])):
            ready, blocked = self.dashboard.controlled_execution_candidates(mock.Mock())
        self.assertEqual([2, 1], [row["file_id"] for row in ready])
        self.assertEqual(leader["target_path"], ready[0]["leader_correction_target"])
        self.assertNotIn("queue_rank", ready[1])
        self.assertEqual([], blocked)
        self.assertEqual(5, query.call_count)
        self.assertIn("queue_rank <= 500 OR file_id = ANY(%s)", query.call_args_list[1].args[1])
        self.assertEqual(([900],), query.call_args_list[1].args[2])

    def test_stale_classification_blocks_even_with_staging_approval(self):
        item = {"file_id": 1, "queue_rank": 1, "effective_lifecycle": "archive",
                "source_path": "/volume1/data/Persoonlijk/Actief/source.pdf",
                "target_path": "/volume1/data/Persoonlijk/Inactief/Old/source.pdf",
                "target_path_basis": "classification_path_mismatch", "content_group_id": "g"}
        with mock.patch.object(self.dashboard, "query_one", return_value={"available": True}), \
             mock.patch.object(self.dashboard, "query_all", side_effect=[[], [], [item], [item], [item], []]):
            ready, blocked = self.dashboard.controlled_execution_candidates(mock.Mock())
        self.assertEqual([], ready)
        self.assertEqual(["classification_path_mismatch"], [r["blocked_reason"] for r in blocked])
        with mock.patch.object(self.dashboard, "db_connect"), \
             mock.patch.object(self.dashboard, "controlled_execution_candidates", return_value=(ready, blocked)):
            preview = self.dashboard.controlled_execution_queue_preview()
        self.assertEqual(1, preview["blocked_candidates"][0]["file_id"])

    def test_host_uses_central_snapshot(self):
        from core.runtime import capacity
        snapshot = {"cpu_percent": 27, "memory_used": 400, "memory_available": 600}
        with mock.patch.object(capacity, "read_snapshot", return_value=snapshot):
            result = self.dashboard.host_metrics()
        self.assertEqual(27, result["cpu_percent"])
        self.assertEqual(400, result["memory_used"])
        self.assertEqual("ready", result["capacity_status"])

    def test_missing_capacity_is_not_reported_as_zero(self):
        from core.runtime import capacity
        with mock.patch.object(capacity, "read_snapshot", side_effect=capacity.CapacityUnavailable):
            result = self.dashboard.host_metrics()
        self.assertNotIn("cpu_percent", result)
        self.assertNotIn("memory_used", result)
        self.assertEqual("capacity_unavailable", result["capacity_status"])

    def test_ai_status_uses_narrow_query_and_preserves_relocated_job(self):
        jobs = [{"file_id": 1, "content_sha256": "abc", "status": "ready",
                 "category_code": "work_career", "family_code": "resumes",
                 "lifecycle": "active", "filename": "old.pdf"}]
        candidates = [{"file_id": 2, "content_sha256": "abc", "filename": "new.pdf",
                       "path": "/volume1/data/Persoonlijk/Actief/new.pdf",
                       "extension": "pdf", "workset_status": "active"}]
        with mock.patch.object(self.dashboard, "db_connect"), \
             mock.patch.object(self.dashboard, "query_all", side_effect=[jobs, candidates, []]) as query, \
             mock.patch.object(self.dashboard, "query_one", return_value={"count": 1}):
            result = self.dashboard.workset_ai_jobs("all")
        sql = query.call_args_list[1].args[1]
        self.assertNotIn("JOIN", sql)
        self.assertNotIn("location", sql)
        self.assertIn("w.content_sha256=ANY(%s)", sql)
        self.assertEqual(2, result["jobs"][0]["file_id"])
        self.assertEqual(1, result["jobs"][0]["requested_file_id"])
        self.assertTrue(result["jobs"][0]["workset_available"])
        self.assertNotIn("content_sha256", result["jobs"][0])

    def test_smb_path_maps_only_data_share(self):
        self.assertEqual(
            r"\\192.168.68.105\data\import\document.docx",
            self.dashboard.smb_path("/volume1/data/import/document.docx"),
        )
        self.assertEqual("", self.dashboard.smb_path("/volume1/private/document.docx"))

    def test_workset_uses_verified_current_physical_location(self):
        self.assertIn("v_workset_current_physical_location", self.dashboard.WORKSET_SELECT)
        self.assertIn("COALESCE(location.current_path, w.path) AS path", self.dashboard.WORKSET_SELECT)
        row = {
            "file_id": 9, "filename": "weg.pdf", "extension": "pdf",
            "path": "/volume1/data/.core/quarantaine/verwijderreview/weg.pdf",
            "registered_path": "/volume1/data/import/weg.pdf",
            "workset_status": "needs_review", "physical_location_status": "verified",
            "physical_location_kind": "deletion_quarantine",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertEqual("quarantine", result["workset_status"])
        self.assertTrue(result["is_deletion_quarantined"])
        self.assertIn(r"\data\.core\quarantaine\verwijderreview", result["smb_path"])
        self.assertIsNotNone(result["target_proposal"])
        self.assertEqual("needs_review", result["target_proposal"]["zone_code"])
        self.assertNotIn("/Persoonlijk/Quarantaine/", result["target_proposal"]["suggested_target_path"])

    def test_content_path_falls_back_when_migration_projection_is_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registered = root / "Persoonlijk" / "Inactief" / "Te beoordelen" / "bestand.pdf"
            registered.parent.mkdir(parents=True)
            registered.write_bytes(b"pdf")
            result = self.dashboard.resolve_existing_managed_path([
                str(root / "Persoonlijk" / "Inactief" / "bestand.pdf"),
                str(registered),
            ], root)
        self.assertEqual(registered, result)

    def test_content_path_never_falls_back_outside_managed_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "managed"
            root.mkdir()
            with self.assertRaises(self.dashboard.HTTPException) as raised:
                self.dashboard.resolve_existing_managed_path([str(Path(directory) / "outside.pdf")], root)
        self.assertEqual(403, raised.exception.status_code)

    def test_quarantine_target_proposal_uses_underlying_active_lifecycle(self):
        row = {
            "file_id": 10, "filename": "document.pdf", "extension": "pdf",
            "path": "/volume1/data/.core/quarantaine/verwijderreview/document.pdf",
            "workset_status": "active", "physical_location_status": "verified",
            "physical_location_kind": "deletion_quarantine",
            "category": "home_living", "document_family": "mortgage_documents",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertEqual("quarantine", result["workset_status"])
        self.assertEqual("active", result["restore_lifecycle"])
        self.assertEqual("active", result["target_proposal"]["zone_code"])
        self.assertIn("/Persoonlijk/Actief/Wonen/Hypotheekdocumenten/", result["target_proposal"]["suggested_target_path"])

    def test_quarantine_review_does_not_reuse_old_quarantine_target_as_manual_input(self):
        script = (ROOT / "dashboard/static/workset.js").read_text(encoding="utf-8")
        self.assertIn("doc.is_deletion_quarantined", script)
        self.assertIn("/volume1/data/persoonlijk/quarantaine/", script)
        source = (ROOT / "dashboard/app.py").read_text(encoding="utf-8")
        self.assertIn("quarantine is the current physical location, not a classification target", source)

    def test_accepted_human_review_counts_as_content_classification(self):
        row = {
            "file_id": 11, "filename": "vacature.docx", "extension": "docx",
            "path": "/volume1/data/import/vacature.docx", "workset_status": "active",
            "latest_review_decision": "accepted",
            "latest_review_category": "work_career",
            "latest_review_family": "vacancies",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertEqual("accepted", result["classification_status"])
        self.assertEqual("work_career", result["effective_category"])
        self.assertEqual("vacancies", result["effective_document_family"])

    def test_similarity_redundant_inherits_leader_and_is_not_independently_reviewed(self):
        row = {
            "file_id": 3361602, "filename": "20260713-240931 1.pdf", "extension": "pdf",
            "path": "/volume1/data/import/20260713-240931 1.pdf", "workset_status": "active",
            "similarity_review_event_id": "39617904-f5f6-40c6-86d0-74c2da573c8c",
            "similarity_leader_file_id": 3361604,
            "similarity_leader_filename": "20260713-240931.pdf",
            "similarity_inherited_category": "finance",
            "similarity_inherited_document_family": "warranties_receipts",
            "similarity_quarantine_phase": "awaiting_approval",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertTrue(result["is_similarity_redundant"])
        self.assertEqual("quarantine", result["workset_status"])
        self.assertEqual("finance", result["effective_category"])
        self.assertEqual("warranties_receipts", result["effective_document_family"])
        self.assertEqual("inherited_similarity_leader", result["effective_family_source"])
        self.assertEqual("accepted", result["classification_status"])
        self.assertIsNone(result["target_proposal"])
        self.assertIsNone(result["review_options"])

    def test_similarity_redundant_controls_are_hidden(self):
        workset = (ROOT / "dashboard/static/workset.js").read_text(encoding="utf-8")
        ai = (ROOT / "dashboard/static/workset-ai.js").read_text(encoding="utf-8")
        self.assertIn("Wacht op quarantaine", workset)
        self.assertIn("Categorie en familie overgenomen", workset)
        self.assertIn("doc.is_similarity_redundant", workset)
        self.assertIn("doc.is_similarity_redundant", ai)

    def test_portal_distinguishes_registered_and_verified_paths(self):
        script = (ROOT / "dashboard/static/workset.js").read_text(encoding="utf-8")
        self.assertIn("Geverifieerd huidig pad", script)
        self.assertIn("Geregistreerd pad; geen geverifieerde migratielocatie", script)

    def test_portal_exposes_historical_path_as_classification_evidence_only(self):
        self.assertIn("v_workset_source_context", self.dashboard.WORKSET_SELECT)
        row = {
            "file_id": 24, "filename": "hypotheek.pdf", "extension": "pdf",
            "path": "/volume1/data/Persoonlijk/Inactief/Te beoordelen/hypotheek.pdf",
            "workset_status": "inactive",
            "source_context_path": "/volume1/data/import/cloud/onedrive/current/Documenten/Woning/hypotheek.pdf",
            "source_context_relative_path": "Woning/hypotheek.pdf",
            "source_context_event_id": "22222222-2222-2222-2222-222222222222",
            "source_context_selection_reason": "earliest_onedrive_documents_path",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertTrue(result["source_context"]["classification_evidence_only"])
        self.assertEqual("home_living", result["target_proposal"]["category_code"])
        self.assertEqual("housing_contracts", result["effective_review_family"])
        self.assertEqual("core_proposal", result["effective_review_family_source"])
        script = (ROOT / "dashboard/static/workset.js").read_text(encoding="utf-8")
        self.assertIn("Classificatiebewijs uit oorspronkelijk pad", script)
        self.assertIn("Dit pad wordt niet als uitvoeringsdoel gebruikt", script)
        self.assertIn("Regelbewijs:", script)
        self.assertIn("gewicht", script)
        self.assertIn("Tegenstrijdige categorie", script)

    def test_ready_ai_family_replaces_general_only_for_filtering(self):
        row = {
            "file_id": 25, "filename": "verklaring.pdf", "extension": "pdf",
            "path": "/volume1/data/Persoonlijk/Inactief/Te beoordelen/verklaring.pdf",
            "workset_status": "inactive", "projected_review_family": "general",
            "ai_proposal_id": "33333333-3333-3333-3333-333333333333",
            "ai_run_id": "44444444-4444-4444-4444-444444444444",
            "ai_status": "ready", "ai_category_code": "finance",
            "ai_family_code": "income_statements", "ai_lifecycle": "archive",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertEqual("general", result["review_family"])
        self.assertEqual("income_statements", result["effective_review_family"])
        self.assertEqual("ai_proposal", result["effective_review_family_source"])

    def test_explicitly_accepted_general_remains_general_filter_family(self):
        row = {
            "file_id": 26, "filename": "hypotheek.pdf", "extension": "pdf",
            "path": "/volume1/data/import/Documenten/Woning/hypotheek.pdf",
            "workset_status": "inactive", "latest_review_decision": "accepted",
            "latest_review_category": "general", "latest_review_family": "general",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertEqual("general", result["effective_review_family"])
        self.assertEqual("accepted_portal_review", result["effective_review_family_source"])

    def test_bulk_classification_includes_underlying_review_status_for_quarantine(self):
        source = (ROOT / "dashboard/app.py").read_text(encoding="utf-8")
        self.assertIn("w.workset_status IN ('active', 'inactive', 'needs_review')", source)
        script = (ROOT / "dashboard/static/workset.js").read_text(encoding="utf-8")
        self.assertIn("!card.querySelector('.review-panel')", script)

    def test_workset_page_offers_quarantine_filter(self):
        html = (ROOT / "dashboard/static/workset.html").read_text(encoding="utf-8")
        self.assertIn('<option value="quarantine">Quarantaine</option>', html)

    def test_human_lifecycle_override_drives_effective_workset_and_target_zone(self):
        future = datetime(2027, 8, 1, tzinfo=timezone.utc)
        resolved = self.dashboard.resolve_effective_lifecycle(
            "inactive", "active", future,
            now=datetime(2026, 8, 17, tzinfo=timezone.utc),
        )
        self.assertEqual("active", resolved["effective_lifecycle"])
        self.assertEqual("active", resolved["workset_status"])

        expired = self.dashboard.resolve_effective_lifecycle(
            "inactive", "active", datetime(2026, 8, 1, tzinfo=timezone.utc),
            now=datetime(2026, 8, 17, tzinfo=timezone.utc),
        )
        self.assertEqual("archive", expired["effective_lifecycle"])
        self.assertEqual("inactive", expired["workset_status"])

    def test_target_preview_accepts_human_activated_workset_candidates(self):
        source = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
        preview = source[source.index("def workset_target_path_preview"):source.index(
            "def target_path_conflicts"
        )]
        self.assertNotIn("w.workset_status = 'active'", preview)
        self.assertIn('lifecycle["effective_lifecycle"]', preview)

    def test_failed_live_target_preview_is_visible_in_portal(self):
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        self.assertIn("Doelpad kon niet worden bijgewerkt.", script)
        self.assertIn("Doelpad wordt bijgewerkt...", script)

    def test_ai_enqueue_converts_database_tuple_to_named_job(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        job_id = uuid.uuid4()
        cursor.description = [
            types.SimpleNamespace(name="id"), types.SimpleNamespace(name="file_id"),
            types.SimpleNamespace(name="content_sha256"), types.SimpleNamespace(name="status"),
        ]
        cursor.fetchone.return_value = (job_id, 42, "a" * 64, "pending")
        row = {
            "file_id": 42, "content_sha256": "a" * 64, "workset_status": "inactive",
            "filename": "contract.pdf", "path": "/volume1/data/import/contract.pdf",
        }
        with mock.patch.dict("os.environ", {
            "CORE_REVIEW_WRITES_ENABLED": "true", "CORE_LLM_ENABLED": "true",
        }), mock.patch.object(
            self.dashboard, "db_connect", return_value=connection,
        ), mock.patch.object(
            self.dashboard, "query_all", side_effect=[[row], [{
                "corrected_lifecycle": "active", "lifecycle_active_until": None,
            }]],
        ):
            result = self.dashboard.create_workset_ai_job({
                "file_id": 42, "idempotency_key": str(uuid.uuid4()),
            })
        self.assertEqual("queued", result["status"])
        self.assertEqual(42, result["job"]["file_id"])
        self.assertNotIn("content_sha256", result["job"])
        parameters = cursor.execute.call_args.args[1]
        self.assertEqual("active", parameters[3])
        self.assertEqual(300, parameters[4])

    def test_staged_documents_remain_pending_after_review_before_pagination(self):
        rows = []
        for i in range(60):
            zone = "Actief" if i < 4 else "Inactief"
            rows.append({
                "file_id": i+1, "content_group_id": str(i), "filename": f"{i}.pdf",
                "extension": "pdf", "path": f"/volume1/data/Persoonlijk/{zone}/Te beoordelen/sub/{i}.pdf",
                "size_bytes": 42, "workset_status": "active" if i < 4 else "inactive",
                "category": None, "document_family": None, "latest_review_id": str(i+1),
                "latest_review_decision": "accepted" if i < 58 else ("passed" if i == 58 else "needs_review"),
            })
        with mock.patch.object(self.dashboard, "db_connect"), mock.patch.object(
            self.dashboard, "query_one", side_effect=[
                {"total": 60, "active": 4, "inactive": 56, "needs_review": 0},
                *[{"available": False}]*3,
            ],
        ), mock.patch.object(self.dashboard, "query_all", return_value=rows):
            result = self.dashboard.workset(status="all", extension="all", search="",
                                            review_state="pending", limit=50, offset=50)
        self.assertEqual(60, result["filtered_total"])
        self.assertEqual(10, len(result["documents"]))
        for key, count in dict(placement=60, reviewed=60, unreviewed=0, deferred=1, accepted=58).items():
            self.assertEqual(count, result["review_summary"][key])
        self.assertFalse(result["safety"]["database_writes"])

    def test_review_uses_current_location_and_distinguishes_placement_from_history(self):
        base = "/volume1/data/Persoonlijk/Actief/"
        target = base + "Werk/Contracten/test.pdf"
        item = dict(path=base+"Te beoordelen/test.pdf", latest_review_id="old",
                    latest_review_decision="accepted", effective_lifecycle="active",
                    latest_review_category="work_career", latest_review_family="employment_documents",
                    latest_proposed_target_path=target)
        flags = self.dashboard.review_filters
        self.assertIn("waiting", flags(item))
        self.assertIn("blocked", flags(dict(item, review_path_conflict=True)))
        self.assertEqual(["reviewed", "completed"], flags(dict(item, current_physical_path=target)))
        self.assertNotIn("placement", flags(dict(item, current_physical_path=base+"Te beoordelen2/test.pdf")))
        self.assertIn("pending", flags(dict(item, current_physical_path=target, latest_review_decision="needs_review")))
        self.assertEqual(["unreviewed", "pending"], flags(dict(path=target)))

    def test_workset_response_is_read_only_and_exposes_reason(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        row = {
            "file_id": 1, "content_group_id": "group", "filename": "document.docx",
            "extension": "docx", "path": "/volume1/data/import/document.docx",
            "size_bytes": 42, "workset_status": "active",
            "reason_code": "filesystem_mtime_within_configured_window",
            "last_qualifying_activity_at": datetime(2026, 8, 1, tzinfo=timezone.utc),
            "category": None, "document_family": None,
            "latest_review_decision": "accepted",
            "latest_review_family": "interview_preparation",
        }
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), mock.patch.object(
            self.dashboard, "query_one", side_effect=[
                {"total": 3, "active": 1, "inactive": 1, "needs_review": 1},
                {"available": False},
                {"available": False},
                {"available": False},
            ],
        ), mock.patch.object(self.dashboard, "query_all", return_value=[row]) as query_all:
            result = self.dashboard.workset(
                status="active", extension="docx", search="document", review_state="all",
                limit=50, offset=0,
            )
        self.assertEqual("read_only", result["mode"])
        self.assertEqual(
            {"database_writes": False, "file_mutations": False, "model_updates": False},
            result["safety"],
        )
        self.assertEqual("not_reviewed", result["documents"][0]["classification_status"])
        self.assertEqual("interview_preparation", result["documents"][0]["effective_document_family"])
        self.assertEqual("accepted_portal_review", result["documents"][0]["effective_family_source"])
        self.assertEqual(
            "interview_preparation",
            result["documents"][0]["target_proposal"]["document_family_code"],
        )
        self.assertLessEqual(len(result["documents"][0]["review_options"]["compact_families"]), 5)
        self.assertEqual("document-taxonomy-v2", result["review_taxonomy"]["version"])
        self.assertIn("filesystem_mtime", result["documents"][0]["reason_code"])
        self.assertEqual(r"\\192.168.68.105\data\import\document.docx", result["documents"][0]["smb_path"])
        params = query_all.call_args.args[2]
        self.assertEqual(("docx", "document", "%document%", "%document%", "%document%"), params)

    def test_source_limits_mutation_to_append_only_review_events(self):
        source = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(source.count("@app.post"), 7)
        self.assertIn("INSERT INTO public.document_review_events", source)
        self.assertEqual(1, source.count("UPDATE public."))
        self.assertIn("UPDATE public.workset_ai_jobs", source)
        self.assertNotIn("DELETE FROM", source)
        self.assertNotIn("shutil.move", source)
        self.assertIn('"model_updates": False', source)
        self.assertIn("ILIKE %s", source)
        self.assertIn("enriched[offset:offset + limit]", source)
        self.assertIn('@app.get("/api/v1/workset/{file_id}/reviews")', source)
        self.assertIn('@app.get("/api/v1/workset/reviews/export")', source)
        self.assertIn("review_decision", source)
        self.assertIn("proposed_category_label", source)
        self.assertIn("proposed_family_label", source)
        self.assertIn("proposed_target_path", source)
        self.assertIn("privacy_classification", source)
        self.assertIn("propose_privacy", source)
        self.assertIn("document_review_batches", source)
        self.assertIn("privacy_confirmation_included", source)
        self.assertIn('target-path-suggestion")', source)
        self.assertIn('target-path-preview")', source)
        self.assertIn("target_path_suggestion_decision", source)
        self.assertIn("proposal_evidence", source)
        self.assertIn("apply_similar_review_proposals", source)
        self.assertIn('@app.post("/api/v1/workset/ai-runs")', source)
        self.assertIn("%s::uuid[]", source)
        self.assertIn('@app.post("/api/v1/workset/nominations")', source)
        self.assertIn("workset_status_unchanged", source)
        self.assertIn("archive_status_unchanged", source)

    def test_filename_filter_and_projection_preserve_directory_and_history(self):
        item = dict(path="/volume1/data/Persoonlijk/Actief/New.pdf",
                    latest_proposed_filename="Earlier.pdf", filename_status="saved",
                    requested_filename="Next.pdf", renamed_after_review=True,
                    latest_proposed_target_path="/volume1/data/Persoonlijk/Inactief/Wonen/Earlier.pdf")
        self.dashboard.project_filename(item)
        self.assertEqual(item["open_filename"], "Next.pdf")
        self.assertIn("filename", self.dashboard.review_filters(item))
        self.assertEqual(item["latest_proposed_target_path"], "/volume1/data/Persoonlijk/Inactief/Wonen/New.pdf")
        item["filename_status"] = "completed"
        self.dashboard.project_filename(item)
        self.assertNotIn("filename", self.dashboard.review_filters(item))
        legacy = dict(path="/example/old.pdf", latest_proposed_filename="new.pdf")
        self.dashboard.project_filename(legacy)
        self.assertEqual(legacy["open_filename"], "new.pdf")

    def test_review_without_distinct_name_is_not_a_filename_proposal(self):
        for value in (None, "", "   ", "old.pdf", " OLD.PDF "):
            item = dict(path="/volume1/data/Persoonlijk/Actief/old.pdf",
                        latest_review_id="reviewed", latest_review_decision="accepted",
                        latest_proposed_target_path="/other/new.pdf", latest_proposed_filename=value)
            self.dashboard.project_filename(item)
            self.assertIsNone(item["open_filename"])
            self.assertNotIn("filename", self.dashboard.review_filters(item))

    def test_filename_request_refuses_readonly_mode(self):
        with mock.patch.object(self.dashboard, "review_writes_enabled", return_value=False), mock.patch.object(
                self.dashboard, "db_connect") as connect:
            with self.assertRaises(self.dashboard.HTTPException) as exc:
                self.dashboard.workset_filename_request({"action": "rename"})
            self.assertEqual(exc.exception.status_code, 403)
            connect.assert_not_called()

    def test_reviewed_cards_expose_saved_refinement_proposals(self):
        source = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
        script = (ROOT / "dashboard/static/workset.js").read_text(encoding="utf-8")
        for field in (
            "latest_proposed_category_label", "latest_proposed_family_label",
            "latest_proposed_target_path", "latest_proposed_filename",
            "latest_proposed_filename_raw",
        ):
            self.assertIn(field, source)
            self.assertIn(field, script)
        self.assertIn("Jouw aanvullende voorstellen", script)
        self.assertIn("event.proposed_family_label", script)
        self.assertIn("event.proposed_filename", script)

    def test_target_path_references_are_cached_while_typing(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        self.dashboard.invalidate_target_path_reference_cache()
        self.dashboard._target_path_reference_cache["filenames"].clear()
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection) as connect, mock.patch.object(
            self.dashboard, "query_one", return_value={"filename": "document.pdf"},
        ), mock.patch.object(self.dashboard, "query_all", return_value=[{
            "proposed_target_path": "/volume1/data/Persoonlijk/Actief/Wonen/document.pdf",
            "proposal_target_path": None,
        }]):
            first = self.dashboard.target_path_reference_data(42)
            second = self.dashboard.target_path_reference_data(42)
        self.assertEqual(first, second)
        self.assertEqual(["/volume1/data/Persoonlijk/Actief/Wonen"], first[1])
        self.assertEqual(1, connect.call_count)
        self.dashboard.invalidate_target_path_reference_cache()
        self.dashboard._target_path_reference_cache["filenames"].clear()

    def test_path_suggestion_frontend_aborts_stale_requests(self):
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        compact = "".join(script.split())
        self.assertIn("pathSuggestionController.abort()", script)
        self.assertIn("signal:pathSuggestionController.signal", compact)
        self.assertIn("sequence!==pathSuggestionSequence", compact)

    def test_deletion_nomination_is_append_only_and_keeps_workset_active(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        nomination_id = uuid.uuid4()
        cursor.fetchone.return_value = (
            nomination_id, datetime(2026, 8, 15, tzinfo=timezone.utc),
            1, "deletion", "nominated",
        )
        row = {
            "file_id": 1, "content_group_id": uuid.uuid4(), "content_sha256": "e" * 64,
            "filename": "document.pdf", "extension": "pdf",
            "path": "/volume1/data/import/document.pdf", "workset_status": "active",
            "category": "finance", "document_family": "tax_documents", "sensitivity": None,
        }
        policy = {
            "id": uuid.uuid4(), "policy_code": "document_retention",
            "policy_version": "retention-nomination-v1",
            "configuration": {"archive_review_days": 0, "deletion_review_days": 90},
        }
        with mock.patch.dict("os.environ", {
            "CORE_REVIEW_WRITES_ENABLED": "true", "CORE_ENVIRONMENT": "acceptance",
        }), mock.patch.object(self.dashboard, "db_connect", return_value=connection), mock.patch.object(
            self.dashboard, "query_one", return_value={"available": True},
        ), mock.patch.object(
            self.dashboard, "query_all", side_effect=[[row], [], [policy]],
        ):
            result = self.dashboard.create_document_lifecycle_nomination({
                "file_id": 1, "idempotency_key": str(uuid.uuid4()),
                "nomination_type": "deletion", "action": "nominated",
                "reason": "Dubbele tijdelijke export",
            })
        sql = cursor.execute.call_args.args[0]
        self.assertIn("INSERT INTO public.document_lifecycle_nomination_events", sql)
        self.assertNotIn("UPDATE", sql)
        self.assertTrue(result["workset_status_unchanged"])
        self.assertTrue(result["archive_status_unchanged"])
        self.assertFalse(result["file_mutations"])
        self.assertEqual("deletion", result["nomination_type"])

    def test_nomination_ui_has_no_popup_and_keeps_card_visible(self):
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        start = script.index("async function submitNomination")
        end = script.index("async function copyText", start)
        nomination = script[start:end]
        self.assertNotIn("prompt(", nomination)
        self.assertNotIn("loadWorkset(", nomination)
        self.assertNotIn(".remove()", nomination)
        self.assertIn(".review-note", nomination)
        self.assertIn("panel.replaceWith(updated)", nomination)
        self.assertIn('aria-pressed="${archive', script)

    def test_stored_ai_proposal_keeps_file_identity_for_portal_refresh(self):
        row = {
            "file_id": 42,
            "path": "/volume1/data/import/document.pdf",
            "filename": "document.pdf",
            "extension": "pdf",
            "workset_status": "inactive",
            "ai_proposal_id": uuid.uuid4(),
            "ai_run_id": uuid.uuid4(),
            "ai_status": "abstained",
            "ai_confidence": "low",
            "ai_relation_kind": "none",
            "ai_reason": "insufficient_evidence",
        }
        result = self.dashboard.enrich_workset_row(row)
        self.assertEqual(42, result["ai_proposal"]["file_id"])

    def test_portal_enhancements_follow_explicit_render_event(self):
        workset = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        ai = (ROOT / "dashboard" / "static" / "workset-ai.js").read_text(encoding="utf-8")
        similar = (ROOT / "dashboard" / "static" / "similar-documents.js").read_text(encoding="utf-8")
        trajectory = (ROOT / "dashboard" / "static" / "trajectory-learning.js").read_text(encoding="utf-8")
        candidates = (ROOT / "dashboard" / "static" / "candidate-families.js").read_text(encoding="utf-8")
        compact_workset = "".join(workset.split())
        compact_ai = "".join(ai.split())
        self.assertIn("newCustomEvent('workset:rendered')", compact_workset)
        self.assertIn("'workset:rendered',decorateBulkCards", compact_workset)
        self.assertIn("'workset:rendered',()=>{decorateAiActions();", compact_ai)
        self.assertIn("'workset:rendered',renderSimilarDocumentProposals", similar)
        self.assertIn("'workset:rendered',renderTrajectoryLearning", trajectory)
        self.assertIn("source_review_event_ids", trajectory)
        self.assertIn("'workset:rendered',renderCandidateFamilies", candidates)
        self.assertIn("candidate.family_label", candidates)
        self.assertIn("source_review_event_ids", candidates)
        self.assertNotIn("MutationObserver", workset + ai + similar + trajectory + candidates)

    def test_original_path_is_clickable_with_compact_copy_icon(self):
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        css = (ROOT / "dashboard" / "static" / "workset.css").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        source = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
        self.assertIn('/api/v1/workset/${encodeURIComponent(doc.file_id)}/content', script)
        self.assertIn('class="copy-original-path"', script)
        self.assertIn('class="open-original-folder"', script)
        self.assertIn('aria-label="Map openen"', script)
        self.assertIn("function folderOpenUrl", script)
        self.assertIn('data-source-file="${wsEsc(doc.file_id)}"', script)
        self.assertIn("source.dataset.sourceFile", script)
        self.assertIn('aria-label="Pad kopiëren"', script)
        compact = "".join(script.split())
        self.assertIn("constvisiblePath=doc.smb_path||doc.path", compact)
        self.assertIn("card.querySelector(':scope>.copy-path')?.remove()", compact)
        self.assertIn(".original-path-row", css)
        self.assertIn('@app.get("/api/v1/workset/{file_id}/content")', source)
        self.assertIn('"inline" if extension in inline_extensions else "attachment"', source)
        self.assertIn("mimetypes.guess_type", source)
        self.assertIn("ms-word", script)
        self.assertIn("ms-excel", script)
        self.assertIn("ms-powerpoint", script)
        self.assertIn("documentOpenUrl(doc,visiblePath)", compact)
        self.assertIn('"/volume1:/volume1:ro"', compose)

    def test_open_document_returns_not_found_for_unknown_file(self):
        connection = mock.MagicMock(); connection.__enter__.return_value = connection
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), mock.patch.object(
            self.dashboard, "query_all", return_value=[],
        ):
            with self.assertRaises(self.dashboard.HTTPException) as raised:
                self.dashboard.open_workset_document(999)
        self.assertEqual(404, raised.exception.status_code)

    def test_context_sort_uses_review_time_for_reviewed_documents(self):
        order = self.dashboard.workset_order_by("context", "reviewed", "all", True)
        self.assertIn("r.created_at DESC NULLS LAST", order)
        self.assertTrue(order.endswith("LOWER(w.filename), w.filename, w.file_id"))

    def test_context_sort_uses_activity_for_open_documents(self):
        order = self.dashboard.workset_order_by("context", "pending", "all", True)
        self.assertIn("w.last_qualifying_activity_at DESC NULLS LAST", order)
        self.assertTrue(order.endswith("LOWER(w.filename), w.filename, w.file_id"))

    def test_explicit_filename_sort_is_deterministic(self):
        ascending = self.dashboard.workset_order_by("filename_asc", "pending", "all", True)
        descending = self.dashboard.workset_order_by("filename_desc", "pending", "all", True)
        self.assertEqual(" ORDER BY LOWER(w.filename), w.filename, w.file_id", ascending)
        self.assertIn("LOWER(w.filename) DESC", descending)
        self.assertTrue(descending.endswith("w.file_id"))

    def test_workset_portal_exposes_sort_control(self):
        html = (ROOT / "dashboard" / "static" / "workset.html").read_text(encoding="utf-8")
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        self.assertIn('id="worksetSort"', html)
        self.assertIn('value="context"', html)
        self.assertIn("sort:ws('worksetSort').value", "".join(script.split()))

    def test_overview_uses_current_filtered_review_count(self):
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        compact = "".join(script.split())
        self.assertIn("[label,state.filteredTotal,'review','huidigefilters']", compact)
        self.assertIn("'Lifecyclebeoordelen',state.worksetSummary.needs_review", compact)
        self.assertIn("review==='pending'?'Tebeoordelen'", compact)

    def test_deferred_and_not_applicable_reviews_have_distinct_labels(self):
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        compact = "".join(script.split())
        self.assertIn("needs_review:'Uitgesteld'", compact)
        self.assertIn("passed:'Nietbeoordelen'", compact)

    def test_persisted_high_privacy_evidence_is_hash_bound_and_blocks_external_llm(self):
        source = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
        self.assertIn("p.content_sha256 = w.content_sha256", source)
        result = self.dashboard.effective_privacy_proposal({
            "filename": "document.pdf", "path": "/volume1/data/document.pdf",
            "content_privacy_classification": "high",
            "content_privacy_confidence": "high",
            "content_privacy_signals": ["personal_financial_data"],
            "content_privacy_rule_version": "document-privacy-v4",
        })
        self.assertEqual("high", result["classification"])
        self.assertEqual("high", result["confidence"])
        self.assertEqual("persisted_content_privacy_evidence", result["reason_code"])
        self.assertIn("personal_financial_data", result["evidence"])
        self.assertFalse(result["external_llm_content_allowed"])

    def test_human_privacy_review_remains_highest_authority(self):
        result = self.dashboard.enrich_workset_row({
            "file_id": 3362435, "filename": "document.pdf", "extension": "pdf",
            "path": "/volume1/data/document.pdf", "workset_status": "inactive",
            "content_privacy_classification": "high",
            "content_privacy_confidence": "high",
            "content_privacy_signals": ["personal_financial_data"],
            "latest_privacy_classification": "medium",
        })
        self.assertEqual("medium", result["effective_privacy_classification"])
        self.assertEqual("human_review", result["privacy_source"])

    def test_ai_lineage_uses_accessible_compact_info_control(self):
        script = (ROOT / "dashboard" / "static" / "workset-ai.js").read_text(encoding="utf-8")
        css = (ROOT / "dashboard" / "static" / "workset.css").read_text(encoding="utf-8")
        self.assertIn('class="ai-info-button"', script)
        self.assertIn('aria-expanded="false"', script)
        self.assertIn('role="tooltip"', script)
        for field in ("confidence", "reason", "privacy_advice", "model_id", "prompt_version", "created_at"):
            self.assertIn(f"proposal.{field}", script)
        self.assertIn(".ai-info:hover .ai-info-popover", css)
        self.assertNotIn("className='ai-proposal'", script)

    def test_similarity_evidence_requires_matching_accepted_source_review(self):
        connection = mock.MagicMock()
        evidence = {
            "status": "consensus_proposal", "score": 1.0,
            "source_review_event_ids": ["aa4aee14-04f1-4e98-9df9-d91123302c83"],
            "related_file_ids": [7], "normalized_identity": "motivatiebrief duo",
        }
        with mock.patch.object(self.dashboard, "query_all", return_value=[{
            "id": evidence["source_review_event_ids"][0], "file_id": 7,
            "corrected_category_code": "work_career",
            "corrected_document_family_code": "motivation_letters",
        }]):
            result = self.dashboard.validated_similarity_evidence(
                connection, evidence, "work_career", "motivation_letters",
            )
        self.assertEqual("normalized_filename_cross_format", result["match_kind"])
        self.assertEqual([7], result["related_file_ids"])

    def test_target_path_suggestion_is_advisory(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        self.dashboard.invalidate_target_path_reference_cache()
        self.dashboard._target_path_reference_cache["filenames"].clear()
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), mock.patch.object(
            self.dashboard, "query_one", return_value={"filename": "aangifte.pdf"},
        ), mock.patch.object(self.dashboard, "query_all", return_value=[{
            "proposed_target_path": "/volume1/data/Persoonlijk/Actief/Geldzaken/Belasting/vorig.pdf",
            "proposal_target_path": None,
        }]):
            result = self.dashboard.workset_target_path_suggestion(
                1, "/volume1/data/Persoonlijk/Actief/Geldzaken/Belastingen",
            )
        self.assertTrue(result["requires_confirmation"])
        self.assertEqual("advisory_only", result["mode"])
        self.assertFalse(result["file_mutations"])

    def test_workset_ai_rejects_more_than_five_selected_documents(self):
        with mock.patch.dict("os.environ", {
            "CORE_REVIEW_WRITES_ENABLED": "true", "CORE_LLM_ENABLED": "true",
        }):
            with self.assertRaises(self.dashboard.HTTPException) as raised:
                self.dashboard.create_workset_ai_run({
                    "idempotency_key": str(uuid.uuid4()), "file_ids": [1, 2, 3, 4, 5, 6],
                    "filter_snapshot": {"status": "active"},
                })
        self.assertEqual(422, raised.exception.status_code)

    def test_changed_category_and_family_recalculate_read_only_preview(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        row = {
            "file_id": 1, "filename": "aangifte.pdf", "extension": "pdf",
            "path": "/volume1/data/import/aangifte.pdf", "workset_status": "active",
            "lifecycle": None,
        }
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), mock.patch.object(
            self.dashboard, "query_all", return_value=[row],
        ):
            result = self.dashboard.workset_target_path_preview(1, "finance", "tax_documents")
        self.assertEqual("live_preview", result["mode"])
        self.assertIn("/Geldzaken/Belastingen/aangifte.pdf", result["suggested_target_path"])
        self.assertFalse(result["database_writes"])
        self.assertFalse(result["file_mutations"])

    def test_bulk_preview_contains_only_compact_confirmation_fields(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        row = {
            "file_id": 1, "content_group_id": uuid.uuid4(), "content_sha256": "c" * 64,
            "filename": "aangifte.pdf", "extension": "pdf",
            "path": "/volume1/data/import/aangifte.pdf", "workset_status": "active",
            "lifecycle": None, "sensitivity": None,
        }
        payload = {"items": [{"file_id": 1, "category": "finance",
                               "family": "tax_documents", "privacy": "medium",
                               "manual_target_path": ""}]}
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection), mock.patch.object(
            self.dashboard, "query_all", return_value=[row],
        ):
            result = self.dashboard.preview_bulk_workset_review(payload)
        self.assertEqual("confirmation_required", result["mode"])
        self.assertEqual({"file_id", "filename", "target_path", "privacy"}, set(result["items"][0]))
        self.assertEqual("medium", result["items"][0]["privacy"])
        self.assertFalse(result["database_writes"])

    def test_bulk_preview_rejects_duplicate_file_selection(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        item = {"file_id": 1, "category": "finance", "family": "tax_documents", "privacy": "medium"}
        with mock.patch.object(self.dashboard, "db_connect", return_value=connection):
            with self.assertRaises(self.dashboard.HTTPException) as raised:
                self.dashboard.preview_bulk_workset_review({"items": [item, item]})
        self.assertEqual(422, raised.exception.status_code)

    def test_bulk_apply_writes_batch_and_separate_target_and_privacy_events(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        batch_id = uuid.uuid4()
        cursor.fetchone.return_value = (batch_id, datetime(2026, 8, 14, tzinfo=timezone.utc))
        cursor.fetchall.return_value = []
        row = {
            "file_id": 1, "content_group_id": uuid.uuid4(), "content_sha256": "d" * 64,
            "filename": "aangifte.pdf", "extension": "pdf",
            "path": "/volume1/data/import/aangifte.pdf", "workset_status": "active",
            "lifecycle": None, "sensitivity": None,
        }
        payload = {"idempotency_key": str(uuid.uuid4()), "items": [{
            "file_id": 1, "category": "finance", "family": "tax_documents",
            "privacy": "medium", "manual_target_path": "",
        }]}
        with mock.patch.dict("os.environ", {"CORE_REVIEW_WRITES_ENABLED": "true"}), mock.patch.object(
            self.dashboard, "db_connect", return_value=connection,
        ), mock.patch.object(self.dashboard, "query_all", return_value=[row]):
            result = self.dashboard.create_bulk_workset_review(payload)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        event_inserts = [sql for sql in statements if "INSERT INTO public.document_review_events" in sql]
        self.assertEqual(2, len(event_inserts))
        self.assertIn("'target_path'", event_inserts[0])
        self.assertIn("'privacy_classification'", event_inserts[1])
        self.assertEqual(1, result["document_count"])
        self.assertEqual(1, result["classification_reviews"])
        self.assertEqual(1, result["privacy_reviews"])
        self.assertFalse(result["file_mutations"])

    def test_corrected_classification_stores_preview_without_manual_path(self):
        result, cursor = self.submit_target_review(None, "employment_documents")
        expected = result["effective_target_proposal"]["suggested_target_path"]
        self.assertIn("/Werk & Loopbaan/Arbeidsdocumenten/", expected)
        self.assertEqual(expected, result["proposed_target_path"])
        self.assertEqual(expected, cursor.execute.call_args.args[1][19])

    def submit_target_review(self, path, family):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        review_id = uuid.uuid4()
        cursor.fetchone.return_value = (
            review_id, datetime(2026, 8, 11, tzinfo=timezone.utc), 1, "accepted",
        )
        row = {
            "file_id": 1, "content_group_id": uuid.uuid4(), "content_sha256": "a" * 64,
            "filename": "ambtseed.pdf", "extension": "pdf",
            "path": "/volume1/data/Persoonlijk/Actief/Werk & Loopbaan/ambtseed.pdf",
            "size_bytes": 42, "workset_status": "active", "category": None,
            "document_family": None, "lifecycle": None,
        }
        with mock.patch.dict("os.environ", {"CORE_REVIEW_WRITES_ENABLED": "true"}), mock.patch.object(
            self.dashboard, "db_connect", return_value=connection,
        ), mock.patch.object(
            self.dashboard, "query_one", return_value={"available": True},
        ), mock.patch.object(
            self.dashboard, "query_all", side_effect=[[row], [], *([[], []] if path else []), []],
        ):
            result = self.dashboard.create_workset_review({
                "file_id": 1, "idempotency_key": str(uuid.uuid4()),
                "decision": "accepted", "corrected_category_code": "work_career",
                "corrected_document_family_code": family,
                "proposed_target_path": path,
            })
        self.assertEqual(str(review_id), result["review_id"])
        return result, cursor

    def test_review_is_append_only_and_does_not_update_model_or_file(self):
        result, cursor = self.submit_target_review("/volume1/data/Persoonlijk/Actief//Werk/file.pdf", "vacancies")
        sql = cursor.execute.call_args_list[0].args[0]
        self.assertIn("INSERT INTO public.document_review_events", sql)
        self.assertNotIn("UPDATE", sql)
        self.assertFalse(result["file_mutations"])
        self.assertFalse(result["model_updates"])
        self.assertEqual("accepted", result["decision"])
        self.assertEqual("work_career", result["corrected_category_code"])
        self.assertEqual("vacancies", result["effective_target_proposal"]["document_family_code"])
        self.assertEqual("/volume1/data/Persoonlijk/Actief/Werk/file.pdf", result["proposed_target_path"])
        self.assertTrue(result["target_path_normalized"])

    def test_privacy_review_is_append_only_learning_evidence(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        review_id = uuid.uuid4()
        cursor.fetchone.return_value = (
            review_id, datetime(2026, 8, 13, tzinfo=timezone.utc), 1, "accepted",
        )
        row = {
            "file_id": 1, "content_group_id": uuid.uuid4(), "content_sha256": "b" * 64,
            "filename": "paspoort.pdf", "extension": "pdf",
            "path": "/volume1/data/Documenten/Identiteit/paspoort.pdf",
            "size_bytes": 905, "workset_status": "inactive", "sensitivity": None,
        }
        with mock.patch.dict("os.environ", {"CORE_REVIEW_WRITES_ENABLED": "true"}), mock.patch.object(
            self.dashboard, "db_connect", return_value=connection,
        ), mock.patch.object(
            self.dashboard, "query_one", return_value={"available": True},
        ), mock.patch.object(
            self.dashboard, "query_all", side_effect=[[row], []],
        ):
            result = self.dashboard.create_workset_review({
                "file_id": 1, "idempotency_key": str(uuid.uuid4()),
                "review_type": "privacy_classification", "decision": "accepted",
                "privacy_classification": "high",
            })
        sql = cursor.execute.call_args_list[0].args[0]
        self.assertIn("INSERT INTO public.document_review_events", sql)
        self.assertIn("'privacy_classification'", sql)
        self.assertNotIn("UPDATE", sql)
        self.assertEqual("high", result["proposal_privacy_classification"])
        self.assertEqual("high", result["privacy_classification"])
        self.assertTrue(result["learning_evidence"])
        self.assertFalse(result["file_mutations"])
        self.assertFalse(result["model_updates"])

    def test_lifecycle_review_can_activate_inactive_document_for_fixed_months(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        review_id = uuid.uuid4()
        cursor.fetchone.return_value = (
            review_id, datetime(2026, 8, 16, tzinfo=timezone.utc), 7, "accepted",
        )
        row = {
            "file_id": 7, "content_group_id": uuid.uuid4(), "content_sha256": "c" * 64,
            "filename": "contract.pdf", "extension": "pdf",
            "path": "/volume1/data/import/contract.pdf", "workset_status": "inactive",
            "reason_code": "outside_activity_window", "activity_confidence": "medium",
        }
        with mock.patch.dict("os.environ", {"CORE_REVIEW_WRITES_ENABLED": "true"}), mock.patch.object(
            self.dashboard, "db_connect", return_value=connection,
        ), mock.patch.object(
            self.dashboard, "query_one", return_value={"available": True},
        ), mock.patch.object(
            self.dashboard, "query_all", side_effect=[[row], []],
        ):
            result = self.dashboard.create_workset_review({
                "file_id": 7, "idempotency_key": str(uuid.uuid4()),
                "review_type": "lifecycle", "decision": "accepted",
                "corrected_lifecycle": "active", "active_months": 9,
            })
        sql = cursor.execute.call_args_list[0].args[0]
        parameters = cursor.execute.call_args_list[0].args[1]
        self.assertIn("'lifecycle'", sql)
        self.assertIn("lifecycle_active_until", sql)
        self.assertEqual(sql.count("%s"), len(parameters))
        self.assertNotIn("UPDATE", sql)
        self.assertEqual("active", result["corrected_lifecycle"])
        self.assertIsNotNone(result["lifecycle_active_until"])
        self.assertTrue(result["workset_status_unchanged"])
        self.assertFalse(result["file_mutations"])

    def test_lifecycle_migration_is_reversible_and_portal_has_both_directions(self):
        migration = (ROOT / "database" / "migrations" / "20260816_add_lifecycle_review_choice.sql").read_text()
        rollback = (ROOT / "database" / "migrations" / "rollback" / "20260816_add_lifecycle_review_choice.sql").read_text()
        script = (ROOT / "dashboard" / "static" / "workset.js").read_text(encoding="utf-8")
        self.assertIn("corrected_lifecycle", migration)
        self.assertIn("lifecycle_active_until", migration)
        self.assertIn("DROP COLUMN IF EXISTS corrected_lifecycle", rollback)
        self.assertIn("Actief maken", script)
        self.assertIn("Inactief / archief", script)
        self.assertIn("active_months", script)


if __name__ == "__main__":
    unittest.main()
