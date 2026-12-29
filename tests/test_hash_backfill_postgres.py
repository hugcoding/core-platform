"""Synthetic PostgreSQL lifecycle tests. No Redis, network shares or production jobs."""
import os
from pathlib import Path
import unittest
from unittest import mock
import sys
import types


@unittest.skipUnless(os.getenv("DB_NAME") == "core_backfill_test", "isolated PostgreSQL required")
class BackfillPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        cls.db = psycopg2.connect(host="127.0.0.1", port=os.environ["DB_PORT"],
                                  dbname="core_backfill_test", user=os.environ["DB_USER"],
                                  password=os.environ["DB_PASS"])
        cls.addClassCleanup(cls.db.close)
        cls.db.autocommit = True
        schema = Path("database/schema/schema.sql").read_text(encoding="utf-8")
        start = schema.index("CREATE TABLE public.scan_sessions (")
        cls.down = Path("database/migrations/rollback/20261229_hash_backfill_progress.sql").read_text()
        up = Path("database/migrations/20261229_hash_backfill_progress.sql").read_text()
        with cls.db.cursor() as cur:
            cur.execute(schema[start:schema.index(");", start)+2])
            cur.execute("ALTER TABLE public.scan_sessions ADD PRIMARY KEY(id)")
            cur.execute(up)
            cur.execute(cls.down)
            cur.execute(up)

    def setUp(self):
        self.cur = self.db.cursor()
        self.addCleanup(self.cur.close)
        self.cur.execute("""INSERT INTO scan_sessions(id,type,backfill_source,files_discovered)
            VALUES(gen_random_uuid(),'hash_backfill','/volume1/synthetic',2) RETURNING id""")
        self.sid = self.cur.fetchone()[0]

    def state(self):
        self.cur.execute("""SELECT status,jobs_enqueued,jobs_processed,backfill_failed,
            backfill_error,finished_at IS NOT NULL FROM scan_sessions WHERE id=%s""",(self.sid,))
        return self.cur.fetchone()

    def seal(self, count=2, error=None):
        self.cur.execute("SELECT advance_hash_backfill(%s,queued=>%s,producer_error=>%s)",
                         (self.sid,count,error))

    def result(self, number, failed=False):
        self.cur.execute("SELECT advance_hash_backfill(%s,%s,%s)",(self.sid,number,failed))

    def test_slow_worker_and_redelivery(self):
        self.seal()
        self.result(1)
        self.result(1)
        self.assertEqual(("running",2,1,0,None,False),self.state())
        self.result(2)
        self.assertEqual(("finished",2,2,0,None,True),self.state())

    def test_worker_first(self):
        self.result(2)
        self.result(1)
        self.assertEqual(("running",0,2,0,None,False),self.state())
        self.seal()
        self.assertEqual(("finished",2,2,0,None,True),self.state())

    def test_dlq_and_late_success(self):
        self.result(1,True)
        self.seal()
        self.result(2)
        self.result(1)
        self.assertEqual(("failed",2,1,1,"worker_failed",True),self.state())

    def test_producer_failure_and_late_worker(self):
        self.seal(1,"enqueue_failed")
        self.result(1)
        self.assertEqual(("failed",1,1,0,"enqueue_failed",True),self.state())

    def test_empty(self):
        self.cur.execute("UPDATE scan_sessions SET files_discovered=0 WHERE id=%s",(self.sid,))
        self.seal(0)
        self.assertEqual(("finished",0,0,0,None,True),self.state())

    def test_rollback_protects_history(self):
        import psycopg2
        try:
            with self.assertRaisesRegex(psycopg2.Error,"rollback blocked"):
                self.cur.execute(self.down)
        finally:
            self.cur.execute("ROLLBACK")
        self.assertEqual("running",self.state()[0])

    def test_scanner_worker_and_dlq_with_synthetic_stream(self):
        import psycopg2.extras
        stubs = {name:mock.MagicMock() for name in ("redis","magic","pyvips","xxhash")}
        with mock.patch.dict(sys.modules,stubs):
            import scanner
            import metadata_worker as worker
        self.cur.execute("""CREATE TEMP TABLE files (
            id serial PRIMARY KEY, path text, extension text DEFAULT 'txt', size_bytes bigint DEFAULT 4,
            modified_at_fs bigint DEFAULT 1, filesystem_device bigint DEFAULT 2, inode bigint DEFAULT 3,
            created_at timestamp, updated_at timestamp, deleted_at timestamp,
            content_sha256 text, content_sha256_at timestamp)""")
        self.cur.execute("""INSERT INTO files(path,size_bytes) VALUES ('/volume1/a_b/ok.txt',4),
            ('/volume1/a_b/error.txt',4),('/volume1/a_b/empty.txt',0),('/volume1/axb/outside.txt',4)""")
        stream = mock.Mock()
        with mock.patch.object(scanner,"get_db",return_value=self.db), mock.patch.object(scanner,"r",stream), \
                mock.patch.object(scanner,"SCAN_ROOT","/volume1"), mock.patch.object(scanner,"protected_path",return_value=False):
            self.assertEqual(2,scanner.run_hash_backfill("/volume1/a_b"))
        first,second = [call.args[1] for call in stream.xadd.call_args_list]
        self.sid = first["scan_session_id"]
        self.assertEqual(self.sid,second["scan_session_id"])
        self.assertEqual(("running",2,0,0,None,False),self.state())
        stat = types.SimpleNamespace(st_size=4,st_mtime=1,st_mtime_ns=1000000000,st_dev=2,st_ino=3)
        with self.db.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur, \
                mock.patch.object(worker,"r",stream), mock.patch.object(worker,"logger"), \
                mock.patch.object(worker.os.path,"normpath",side_effect=lambda x:x), \
                mock.patch("core.finance.privacy.protected_path",return_value=False), \
                mock.patch.object(worker.os,"stat",return_value=stat), \
                mock.patch.object(worker,"hash_full_sha256",side_effect=["a"*64,None]), \
                mock.patch.object(worker,"recompute_golden_group") as group:
            self.db.autocommit = False
            try:
                worker.handle_message(self.db,cur,"synthetic","1-0",first)
                worker.handle_message(self.db,cur,"synthetic","2-0",second)
                worker.handle_message(self.db,cur,"synthetic","2-0",second)
            finally:
                self.db.rollback()
                self.db.autocommit = True
            self.assertEqual(1,group.call_count,stream.xadd.call_args_list)
        self.assertEqual(("failed",2,1,1,"worker_failed",True),self.state())
        self.assertEqual(self.sid,stream.xadd.call_args.args[1]["scan_session_id"])
        self.assertEqual(3,stream.xack.call_count)
        self.assertEqual(3,stream.xadd.call_count)
        self.cur.execute("SELECT count(content_sha256) FROM files")
        self.assertEqual(1,self.cur.fetchone()[0])
