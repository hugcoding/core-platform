from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import sys

from dashboard import onedrive_monitor as m

NOW = datetime(2027, 1, 2, 13, 20, tzinfo=timezone.utc)
ROOT = {"id": "r", "folder": {}}
FOLDER = {"id": "d", "folder": {}, "name": "map", "parentReference": {"id": "r"}}
FILE = {"id": "a", "file": {}, "name": "a", "parentReference": {"id": "d"}, "size": 6}


def health():
    return dict(errors=[], services=[dict(name=k, state="healthy") for k in
                                     ("scanner", "metadata_worker", "watcher")],
                metrics=dict(polling_queue=0, realtime_queue=0, dlq=0),
                full_scans=[dict(status="finished", finished_at=NOW.isoformat(),
                                 jobs_enqueued=0, jobs_processed=0,
                                 counts=dict(new=0, changed=0, cache_only=0, evicted=0,
                                             unverified=0, absent=0, deletes=0))])


class Monitor(TestCase):
    def test_graph_pages_and_delete(self):
        get = Mock(side_effect=[ROOT, {"value": [FILE, dict(FILE, id="b")],
                                       "@odata.nextLink": m.GRAPH + "/next"},
                                {"value": [FOLDER, {"id": "b", "deleted": {}}],
                                 "@odata.deltaLink": "end"}])
        self.assertEqual(m.graph_snapshot(get), {"map/a": 6})

    def test_local_fallback_scope(self):
        get = Mock(side_effect=[ROOT, m.DeltaUnsupported(), {"value": [FOLDER]}, {"value": [FILE]}])
        self.assertEqual(m.graph_snapshot(get), {"map/a": 6})
        self.assertIn("/items/r/children", get.call_args_list[2].args[0])

    def test_unsafe_paging(self):
        get = Mock(side_effect=[ROOT, {"value": [], "@odata.nextLink": "https://other.invalid"}])
        with self.assertRaises(ValueError):
            m.graph_snapshot(get)
        self.assertEqual(get.call_count, 2)

    def test_compare(self):
        nas = {"a": 2, "b": 4, "Te beoordelen/a": 8, "q.XML": 1}
        counts = m.compare(nas, {"a": 3, "q.XML": 1, "conflictkopie": 7}, nas, {"b"})
        self.assertEqual([counts[k] for k in ("expected", "missing", "extra", "size",
                                               "leaked", "index", "returned", "conflicts")],
                         [2, 1, 2, 1, 1, 0, 1, 1])

    def test_daily(self):
        self.assertTrue(m.due(NOW))
        self.assertFalse(m.due(NOW.replace(minute=19)))

    def test_stale_scan_and_dlq(self):
        data = health()
        self.assertFalse(any(m.pulse(data, NOW).values()))
        data["metrics"]["dlq"] = 1
        self.assertEqual(m.pulse(data, NOW.replace(day=5))["scan"], 1)
        self.assertEqual(m.pulse(data, NOW)["dlq"], 1)

    def test_rotation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "synocloudsync.log").write_text("2027-01-02T12:00:00+00:00 [ERROR] x")
            (root / "synocloudsync.log.1").write_text("2026-12-30T12:00:00+00:00 [ERROR] y")
            self.assertEqual(m.log_errors(NOW, root), 1)
            with self.assertRaises(ValueError):
                m.log_errors(NOW.replace(day=5), root)

    def test_incomplete_graph(self):
        requests = Mock()
        requests.get.return_value.json.return_value = health()
        nas = {"a": 1}
        with patch.dict(sys.modules, requests=requests), patch.object(m, "local", return_value=nas), \
             patch.object(m, "inventory", return_value=(nas, set())), patch.object(m, "log_errors", return_value=0), \
             patch.object(m, "cloud", side_effect=[nas, ValueError("private")]):
            self.assertEqual(m.observe(None, NOW)[0], "ok")
            status, _, gaps = m.observe(None, NOW)
            self.assertEqual((status, gaps), ("incomplete", ["Graph"]))
