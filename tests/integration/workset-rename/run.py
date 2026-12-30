"""Run against an empty, disposable local scrum212_test database. Rolls back all SQL."""
import hashlib
import tempfile
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg2
from psycopg2.extras import RealDictCursor
from core.execution.workset_rename import process_rename, rename_verified
from core.organization.workset_filename import request_name

ROOT = Path(__file__).resolve().parents[3]
conn = psycopg2.connect(host="127.0.0.1", port=55312, user="coretest", dbname="scrum212_test",
                        cursor_factory=RealDictCursor)
cur = conn.cursor()


def query(connection, sql, args):
    cur.execute(sql, args)
    return cur.fetchall()


def exercise(folder):
    cur.execute("""
        CREATE TABLE files(id bigint PRIMARY KEY,filename text,path text,content_sha256 text,
            filesystem_device bigint,inode bigint,hash_path text,last_mutation_type text,
            updated_at timestamptz,deleted_at timestamptz);
        CREATE TABLE v_latest_document_review(id uuid DEFAULT gen_random_uuid(),file_id bigint,
            review_type text,proposed_filename_raw text,proposed_filename text,
            reviewer text,created_at timestamptz default now(),content_sha256 text);
        INSERT INTO files VALUES (2,'old.pdf','/volume1/data/Persoonlijk/Actief/old.pdf','fixture',1,2);
        INSERT INTO v_latest_document_review(file_id,review_type,proposed_filename,content_sha256)
            VALUES (2,'target_path','saved.pdf','fixture');
        CREATE TABLE file_events(id bigserial,file_id bigint,event_type text,source text,
            old_path text,new_path text,reason text,signals jsonb,created_at timestamptz default now());
        CREATE VIEW v_active_document_workset AS SELECT id file_id FROM files;
        CREATE TABLE v_personal_migration_item_status(file_id bigint,plan_id uuid,id bigint,
            source_path text,target_path text,effective_lifecycle text,current_status text,status_changed_at timestamptz);
        CREATE TABLE personal_migration_plan_items(id bigint,deletion_nomination_id uuid);
        CREATE TABLE controlled_execution_batch_items(batch_id uuid,file_id bigint);
        CREATE TABLE v_controlled_execution_batch_progress(id uuid,batch_status text);
        CREATE TABLE v_active_document_lifecycle_nominations(file_id bigint,nomination_type text);
    """)
    migration = (ROOT / 'database/migrations/20261230_workset_filename_requests.sql').read_text(encoding="utf8")
    for _ in range(2):
        cur.execute(migration.replace('BEGIN;', '').replace('COMMIT;', ''))
    cur.execute("UPDATE v_latest_document_review SET proposed_filename=NULL WHERE file_id=2")
    cur.execute("SELECT status,filename FROM v_workset_filename_requests WHERE file_id=2")
    assert cur.fetchall()==[dict(status='saved',filename='saved.pdf')]
    path = "/volume1/data/Persoonlijk/Actief/Te beoordelen/test.pdf"
    file = folder / 'test.pdf'
    file.write_bytes(b'fixture')
    sha = hashlib.sha256(b'fixture').hexdigest()
    cur.execute("INSERT INTO files VALUES (1,'test.pdf',%s,%s,%s,%s)",
                (path,sha,file.stat().st_dev,file.stat().st_ino))
    cur.execute("INSERT INTO personal_migration_plan_items VALUES (1,NULL)")
    cur.execute("""INSERT INTO v_personal_migration_item_status VALUES
                   (1,NULL,1,'origin',%s,'active','verified',now()-interval '1 day')""",(path,))
    def submit(action, **values):
        return request_name(conn, dict(dict(file_id=1,source_path=path,content_sha256=sha,
                            filename="Nieuw",action=action,idempotency_key=str(uuid.uuid4())), **values),
                            query,"tester")
    cur.execute("INSERT INTO files(id,path,deleted_at) VALUES (3,%s,now())",(path.replace('test.pdf','Nieuw.pdf'),))
    try:
        submit("preview")
        raise AssertionError("historical unique path was ignored")
    except ValueError:
        pass
    cur.execute("UPDATE files SET path='other' WHERE id=3")
    saved = submit("save")
    assert saved['status']=='saved' and file.exists()
    assert submit("preview")['filename']=='Nieuw.pdf'
    try:
        submit("rename",confirmed_name='wrong.pdf')
        raise AssertionError("incorrect confirmation accepted")
    except ValueError:
        pass
    job=submit("rename",confirmed_name='Nieuw.pdf')
    assert job['status']=='queued' and submit('rename',idempotency_key=job['id'])==job
    try:
        submit("rename",confirmed_name="Nieuw.pdf")
        raise AssertionError("duplicate request accepted")
    except ValueError:
        pass
    worker = Mock(wraps=conn)
    worker.commit = Mock()  # Keep the entire fixture inside a rollback-only transaction.
    def fixture_rename(src,dst,request):
        return rename_verified(folder/src.name,folder/dst.name,request)
    with patch('core.execution.workset_rename.rename_verified',side_effect=FileExistsError()):
        assert process_rename(worker)
    cur.execute('SELECT path FROM files WHERE id=1')
    assert cur.fetchone()['path']==path and file.exists()
    submit('rename',confirmed_name='Nieuw.pdf')
    with patch('core.execution.workset_rename.rename_verified',fixture_rename):
        assert process_rename(worker)
        assert not process_rename(worker)
    cur.execute("""SELECT f.id,f.filename,f.path,l.current_path,e.event_type,e.old_path
                   FROM files f JOIN file_events e ON e.file_id=f.id
                   JOIN v_workset_current_physical_location l ON l.file_id=f.id""")
    rows=cur.fetchall()
    assert len(rows)==1 and rows[0]['id']==1 and rows[0]['event_type']=='RENAMED'
    assert rows[0]['old_path']==path and rows[0]['current_path']==rows[0]['path']==path.replace('test.pdf','Nieuw.pdf')
    assert (folder/'Nieuw.pdf').read_bytes()==b'fixture'
    cur.execute('SELECT status FROM v_workset_filename_requests WHERE file_id=1 ORDER BY created_at')
    assert [r['status'] for r in cur.fetchall()]==['saved','blocked','completed']


try:
    with tempfile.TemporaryDirectory() as temp:
        exercise(Path(temp).resolve())
    print('PASS PostgreSQL: migration twice, save, preview, confirm, replay, worker, identity, location, history')
finally:
    conn.rollback()
    conn.close()
