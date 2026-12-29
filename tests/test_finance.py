"""Synthetic-only parser, privacy, API and real PostgreSQL integration tests."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from cryptography.fernet import Fernet
from core.finance.camt import parse, NS, ImportErrorCode
from core.finance.privacy import protected_path, deny_generic_access

IBAN='NL91ABNA0417164300'  # Public format example; all transactions are fabricated.


def sample(message='synthetic',count=1,description='SYNTHETIC CANARY',amount='12.34'):
    entry=f'''<Ntry><Amt Ccy="EUR">{amount}</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts>BOOK</Sts>
    <BookgDt><Dt>2026-09-01</Dt></BookgDt><ValDt><Dt>2026-09-01</Dt></ValDt>
    <NtryDtls><TxDtls><Refs><EndToEndId>NOTPROVIDED</EndToEndId></Refs>
    <RltdPties><Cdtr><Nm>Synthetische winkel</Nm></Cdtr></RltdPties>
    <RmtInf><Ustrd>{description}</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>'''
    return f'''<?xml version="1.0" encoding="UTF-8"?><Document xmlns="{NS}"><BkToCstmrStmt>
    <GrpHdr><MsgId>{message}</MsgId></GrpHdr><Stmt><Id>synthetic-statement</Id><Acct><Id><IBAN>{IBAN}</IBAN></Id></Acct>
    {entry*count}</Stmt></BkToCstmrStmt></Document>'''.encode()


def with_summary(source, fields):
    return source.replace(b'</Acct>', b'</Acct><TxsSummry>'+fields+b'</TxsSummry>')


def with_period(start, end):
    period = f'<FrToDt><FrDtTm>{start}</FrDtTm><ToDtTm>{end}</ToDtTm></FrToDt>'
    return sample().replace(b'<Acct>', period.encode()+b'<Acct>')


class ParserTests(unittest.TestCase):
    def test_summary_counts_entries_once_and_checks_each_side(self):
        source = sample(count=2).replace(b'DBIT', b'CRDT', 1).replace(b'12.34', b'2.30', 1)
        source = source.replace(b'</TxDtls>', b'</TxDtls><TxDtls/>')
        fields = (b'<TtlNtries><NbOfNtries>2</NbOfNtries><Sum>14.64</Sum>'
                  b'<TtlNetNtryAmt>10.04</TtlNetNtryAmt><CdtDbtInd>DBIT</CdtDbtInd></TtlNtries>'
                  b'<TtlCdtNtries><NbOfNtries>1</NbOfNtries><Sum>2.30</Sum></TtlCdtNtries>'
                  b'<TtlDbtNtries><Sum>12.34</Sum></TtlDbtNtries>')
        self.assertEqual(2, len(parse(with_summary(source, fields)).entries))
        for old, new, code in [
                (b'>2<', b'>9<', 'entry_count_mismatch'),
                (b'>1<', b'>0<', 'entry_count_mismatch'),
                (b'>2<', b'>2.0<', 'invalid_entry_count'),
                (b'14.64', b'10.04', 'summary_amount_mismatch'),
                (b'10.04', b'14.64', 'summary_amount_mismatch'),
                (b'2.30', b'2.31', 'summary_amount_mismatch'),
                (b'12.34', b'NaN', 'invalid_summary_amount'),
                (b'DBIT', b'CRDT', 'summary_direction_mismatch'),
                (b'<Sum>', b'<Sum>0</Sum><Sum>', 'ambiguous_field')]:
            with self.subTest(old=old), self.assertRaisesRegex(ImportErrorCode, '^'+code+'$'):
                parse(with_summary(source, fields.replace(old, new)))

    def test_period_uses_local_booking_day_inclusive(self):
        start, end = '2026-09-01T00:00:00+02:00', '2026-09-01T23:59:59+02:00'
        source = with_period(start, end).replace(b'<ValDt><Dt>2026-09-01', b'<ValDt><Dt>2026-08-31')
        self.assertEqual(1, len(parse(source).entries))
        for left, right in [(end, start), (start, end[:-6]), ('2026-02-30T00:00:00+02:00', end)]:
            with self.assertRaisesRegex(ImportErrorCode, '^invalid_statement_period$'):
                parse(with_period(left, right))
        for day in (b'2026-08-31', b'2026-09-02'):
            with self.assertRaisesRegex(ImportErrorCode, '^booking_outside_period$'):
                parse(source.replace(b'<BookgDt><Dt>2026-09-01', b'<BookgDt><Dt>'+day))

    def test_decimal_direction_and_locator(self):
        p=parse(sample(count=2))
        self.assertEqual(['-12.34','-12.34'],[e.amount for e in p.entries])
        self.assertEqual(['stmt:1/entry:1','stmt:1/entry:2'],[e.locator for e in p.entries])
        self.assertEqual(0,p.balances_checked)

    def test_invalid_and_unsafe_are_codes_only(self):
        for data,code in [(b'<!DOCTYPE x [<!ENTITY x SYSTEM "file:///private">]><x/>','unsafe_xml'),
                          (sample().replace(NS.encode(),b'wrong'),'unsupported_namespace'),
                          (sample(amount='NaN'),'invalid_amount'),
                          (sample().replace(b'2026-09-01',b'2026-02-30'),'invalid_date')]:
            with self.assertRaises(ImportErrorCode) as err: parse(data)
            self.assertEqual(code,str(err.exception))

    def test_balances(self):
        balance=lambda kind,amount: f'<Bal><Tp><CdOrPrtry><Cd>{kind}</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">{amount}</Amt><CdtDbtInd>CRDT</CdtDbtInd></Bal>'
        source=sample().replace(b'</Acct>',('</Acct>'+balance('OPBD','20.00')+balance('CLBD','7.66')).encode())
        self.assertEqual(1,parse(source).balances_checked)
        with self.assertRaisesRegex(ImportErrorCode,'balance_mismatch'): parse(source.replace(b'7.66',b'7.67'))

    def test_reversal_does_not_double_negate_and_details_not_double_counted(self):
        data=sample().replace(b'<Sts>',b'<RvslInd>YES</RvslInd><Sts>')
        self.assertEqual('-12.34',parse(data).entries[0].amount)
        detail=b'<TxDtls><RmtInf><Ustrd>second detail</Ustrd></RmtInf></TxDtls>'
        p=parse(sample().replace(b'</NtryDtls>',detail+b'</NtryDtls>'))
        self.assertEqual(1,len(p.entries));self.assertEqual(2,len(p.entries[0].details))

    def test_privacy_boundary(self):
        self.assertTrue(protected_path('/volume1/data/import/finance/a.xml'))
        self.assertFalse(protected_path('/volume1/data/import/finance-other/a.xml'))
        with self.assertRaisesRegex(PermissionError,'finance_source_protected'):
            deny_generic_access('/volume1/data/import/finance/a.xml')

    def test_generic_privacy_classification(self):
        from core.organization.privacy_classification import propose_privacy
        result=propose_privacy({'path':'/volume1/data/import/finance/a.xml'})
        self.assertEqual('high',result['classification'])
        self.assertFalse(result['external_llm_content_allowed'])

    def test_resource_gate_fails_closed_and_respects_execution(self):
        from unittest.mock import MagicMock
        from finance_worker import gate
        conn=MagicMock();client=MagicMock()
        conn.cursor.return_value.__enter__.return_value.fetchone.return_value={'busy':True,'sessions':0}
        with patch('finance_worker.host_resources',return_value={'cpu_load_percent':0,'available_memory_mib':9999}),patch('finance_worker.stream_lag',return_value=0):
            self.assertEqual('controlled_execution_priority',gate(conn,client))
        with patch('finance_worker.host_resources',return_value={'cpu_load_percent':99,'available_memory_mib':9999}):
            self.assertEqual('waiting_for_cpu',gate(conn,client))
        with patch('finance_worker.host_resources',return_value={'cpu_load_percent':0,'available_memory_mib':1}):
            self.assertEqual('waiting_for_memory',gate(conn,client))


@unittest.skipUnless(os.getenv('DB_NAME')=='core_finance_test','isolated PostgreSQL required')
class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.finance import router,finance_boundary
        cls.temp=tempfile.TemporaryDirectory(); cls.root=Path(cls.temp.name)
        cls.secrets=cls.root/'secret.json'
        cls.secrets.write_text(json.dumps({'data_key':Fernet.generate_key().decode(),'session_key':Fernet.generate_key().decode(),
            'identity_key':'synthetic-key','access_hash':hashlib.sha256(b'synthetic-access').hexdigest()}))
        os.environ['CORE_FINANCE_SECRET_FILE']=str(cls.secrets);os.environ['CORE_FINANCE_ENABLED']='true'
        cls.admin=psycopg2.connect(host=os.environ['DB_HOST'],port=os.getenv('DB_PORT','5432'),
            user=os.environ['DB_USER'],password=os.environ['DB_PASS'],dbname='core_finance_test')
        cls.admin.autocommit=True
        with cls.admin.cursor() as cur:
            cur.execute('''CREATE TABLE public.folders(id serial PRIMARY KEY,path text UNIQUE);
            CREATE TABLE public.files(id serial PRIMARY KEY,folder_id integer REFERENCES folders(id),filename text,path text UNIQUE,
            extension text,size_bytes bigint,mime_type text,source text,content_sha256 text);
            CREATE VIEW public.v_controlled_execution_batch_progress AS SELECT NULL::uuid AS id,NULL::text AS batch_status WHERE false;''')
            up=Path('database/migrations/20260916_add_finance_mvp.sql').read_text()
            down=Path('database/migrations/rollback/20260916_add_finance_mvp.sql').read_text()
            cur.execute(up);cur.execute(down);cur.execute(up)
            names_up=Path('database/migrations/20260916_add_finance_account_names.sql').read_text()
            names_down=Path('database/migrations/rollback/20260916_add_finance_account_names.sql').read_text()
            cur.execute(names_up);cur.execute(names_down);cur.execute(names_up)
            suggestions_up=Path('database/migrations/20260917_add_finance_suggestion_audit.sql').read_text()
            suggestions_down=Path('database/migrations/rollback/20260917_add_finance_suggestion_audit.sql').read_text()
            cur.execute(suggestions_up);cur.execute(suggestions_down);cur.execute(suggestions_up)
            classification_up=Path('database/migrations/20260918_add_finance_classification.sql').read_text(encoding='utf-8')
            classification_down=Path('database/migrations/rollback/20260918_add_finance_classification.sql').read_text(encoding='utf-8')
            cur.execute(classification_up);cur.execute(classification_down);cur.execute(classification_up)
            groups_up=Path('database/migrations/20260923_add_finance_wealth_groups.sql').read_text(encoding='utf-8')
            groups_down=Path('database/migrations/rollback/20260923_add_finance_wealth_groups.sql').read_text(encoding='utf-8')
            cur.execute(groups_up);cur.execute(groups_down);cur.execute(groups_up)
            balances_up=Path('database/migrations/20260923_add_finance_bank_balances.sql').read_text(encoding='utf-8')
            balances_down=Path('database/migrations/rollback/20260923_add_finance_bank_balances.sql').read_text(encoding='utf-8')
            cur.execute(balances_up);cur.execute(balances_down);cur.execute(balances_up)
            refs_up=Path('database/migrations/20260924_add_finance_bank_references.sql').read_text(encoding='utf-8')
            refs_down=Path('database/migrations/rollback/20260924_add_finance_bank_references.sql').read_text(encoding='utf-8')
            cur.execute(refs_up);cur.execute(refs_down);cur.execute(refs_up)
            local_up=Path('database/migrations/20260925_add_finance_local_classification.sql').read_text()
            local_down=Path('database/migrations/rollback/20260925_add_finance_local_classification.sql').read_text()
            cur.execute(local_up);cur.execute(local_down);cur.execute(local_up)
            recurring_up=Path('database/migrations/20260930_add_finance_recurring.sql').read_text()
            recurring_down=Path('database/migrations/rollback/20260930_add_finance_recurring.sql').read_text()
            cur.execute(recurring_up);cur.execute(recurring_down);cur.execute(recurring_up)
            reviews_up=Path('database/migrations/20260930_add_finance_recurring_reviews.sql').read_text()
            reviews_down=Path('database/migrations/rollback/20260930_add_finance_recurring_reviews.sql').read_text()
            cur.execute(reviews_up);cur.execute(reviews_down);cur.execute(reviews_up)
            links_up=Path('database/migrations/20261001_add_finance_recurring_links.sql').read_text()
            links_down=Path('database/migrations/rollback/20261001_add_finance_recurring_links.sql').read_text()
            cur.execute(links_up);cur.execute(links_down);cur.execute(links_up)
            phases_up=Path('database/migrations/20261005_add_finance_categorization_phases.sql').read_text()
            phases_down=Path('database/migrations/rollback/20261005_add_finance_categorization_phases.sql').read_text()
            cur.execute(phases_up);cur.execute(phases_down);cur.execute(phases_up)
            bank_up=Path('database/migrations/20261006_add_finance_bank_types.sql').read_text()
            bank_down=Path('database/migrations/rollback/20261006_add_finance_bank_types.sql').read_text()
            cur.execute(bank_up);cur.execute(bank_down);cur.execute(bank_up)
            toggle_up=Path('database/migrations/20261006_add_finance_llm_toggle.sql').read_text()
            toggle_down=Path('database/migrations/rollback/20261006_add_finance_llm_toggle.sql').read_text()
            cur.execute(toggle_up);cur.execute(toggle_down);cur.execute(toggle_up)
            rules_up=Path('database/migrations/20261007_add_finance_local_rules.sql').read_text()
            rules_down=Path('database/migrations/rollback/20261007_add_finance_local_rules.sql').read_text()
            cur.execute(rules_up);cur.execute(rules_down);cur.execute(rules_up)
            transfer_up=Path('database/migrations/20261010_add_finance_own_transfers.sql').read_text()
            transfer_down=Path('database/migrations/rollback/20261010_add_finance_own_transfers.sql').read_text()
            cur.execute(transfer_up);cur.execute(transfer_down);cur.execute(transfer_up)
            income_up=Path('database/migrations/20261016_add_finance_income_patterns.sql').read_text()
            income_down=Path('database/migrations/rollback/20261016_add_finance_income_patterns.sql').read_text()
            cur.execute(income_up);cur.execute(income_down);cur.execute(income_up)
        with cls.admin.cursor() as cur:
            up=Path('database/migrations/20261025_add_finance_event_recognition.sql').read_text()
            down=Path('database/migrations/rollback/20261025_add_finance_event_recognition.sql').read_text()
            cur.execute(up);cur.execute(down);cur.execute(up)
        with cls.admin.cursor() as cur:
            up=Path('database/migrations/20261025_add_finance_recognition_review.sql').read_text()
            down=Path('database/migrations/rollback/20261025_add_finance_recognition_review.sql').read_text()
            cur.execute(up);cur.execute(down);cur.execute(up)
        with cls.admin.cursor() as cur:
            cur.execute(Path('database/migrations/20261227_finance_event_audit.sql').read_text())
            cur.execute(Path('database/migrations/rollback/20261227_finance_event_audit.sql').read_text())
            cur.execute(Path('database/migrations/20261227_finance_event_audit.sql').read_text())
        app=FastAPI();app.middleware('http')(finance_boundary);app.include_router(router)
        cls.client=TestClient(app);cls.client.headers['origin']='http://testserver'
        response=cls.client.post('/api/v1/finance/session',json={'code':'synthetic-access'})
        assert response.status_code==200

    @classmethod
    def tearDownClass(cls):
        cls.admin.close(); cls.temp.cleanup()

    def import_file(self,data,name=None):
        from core.finance.store import connection,import_bytes
        path=self.root/(name or str(uuid.uuid4())+'.xml')
        with connection(worker=True) as conn:
            return import_bytes(conn,path,data)

    def test_91_local_categorization_owner_priority_learning_and_stop(self):
        from core.finance.store import connection,enqueue
        from core.finance.local_classification import step as phase_step,VERSION
        def step(conn,job,cache,infer):
            more=phase_step(conn,job,cache,infer)
            if more and cache.get('phase')=='llm':
                # Preserve the old assertions while exercising CORE first and a commit boundary.
                conn.commit()
                return phase_step(conn,job,cache,infer)
            return more
        from tests.test_finance_bank_references import numbered,account
        from unittest.mock import Mock
        import psycopg2
        party='Synthetic local merchant '+uuid.uuid4().hex
        def new_transaction():
            data=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99111)
            data=data.replace(b'Synthetische winkel',party.encode()).replace(b'</RltdPties>',
                ('<CdtrAcct><Id><IBAN>'+account(99112)+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
            self.import_file(data)
            with self.admin.cursor() as cur:
                cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1')
                return str(cur.fetchone()[0])
        def queue(tid):
            with self.admin.cursor() as cur:
                cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
            with connection() as conn,conn.cursor() as cur:
                jid=enqueue(cur,'categorize')
                cur.execute('INSERT INTO finance.finance_categorization_targets(job_id,transaction_id) VALUES (%s,%s)',(jid,tid))
                return jid
        def visible(tid):
            with connection() as conn,conn.cursor() as cur:
                cur.execute('SELECT * FROM finance.v_transactions WHERE id=%s',(tid,));return cur.fetchone()
        def manual(tid,category='boodschappen'):
            before=visible(tid)
            response=self.client.post('/api/v1/finance/transactions/'+tid+'/classification',json={
                'key':str(uuid.uuid4()),'previous':str(before['review_id']) if before['review_id'] else None,
                'category':category,'transaction_type':'EXPENSE'})
            self.assertEqual(200,response.status_code,response.text)
        tid=new_transaction();same_context=new_transaction();jid=queue(tid)
        with connection() as conn,conn.cursor() as cur:cur.execute('INSERT INTO finance.finance_categorization_targets(job_id,transaction_id) VALUES (%s,%s)',(jid,same_context))
        cache={}
        infer=Mock(return_value={'category':'vervoer','subcategory':None,'confidence':.9})
        from core.finance import local_classification as local
        with patch.object(local,'decide',wraps=local.decide) as grouped:
            with connection(worker=True) as conn:self.assertTrue(step(conn,jid,cache,infer))
        self.assertEqual(3,grouped.call_count)
        self.assertIsNotNone(visible(same_context)["category_code"])
        with connection(worker=True) as conn:self.assertFalse(step(conn,jid,cache,infer))
        self.assertEqual(1,infer.call_count)
        row=visible(tid);self.assertEqual('AI',row['classification_source']);self.assertFalse(row['confirmed'])
        jid=queue(tid);infer.reset_mock()
        with connection(worker=True) as conn:step(conn,jid,{},infer)
        infer.assert_not_called();self.assertEqual('vervoer',visible(tid)['category_code'])
        manual(tid);jid=queue(tid);infer.reset_mock()
        with connection(worker=True) as conn:step(conn,jid,{},infer)
        infer.assert_not_called();self.assertEqual('boodschappen',visible(tid)['category_code'])
        with self.assertRaises(psycopg2.Error):
            with connection(worker=True) as conn,conn.cursor() as cur:
                cur.execute("""INSERT INTO finance.finance_review_events(transaction_id,category_code,transaction_type,
                    classification_source,confirmed,actor,idempotency_key,payload_digest,model_version,supersedes_event_id)
                    VALUES (%s,'vervoer','EXPENSE','AI',false,'finance-local',%s,'synthetic',%s,%s)""",
                    (tid,str(uuid.uuid4()),VERSION+':synthetic',visible(tid)['review_id']))
        other=new_transaction();jid=queue(other)
        with connection(worker=True) as conn:step(conn,jid,{},infer)
        infer.assert_not_called();row=visible(other)
        self.assertEqual('MERCHANT',row['classification_source']);self.assertEqual('boodschappen',row['category_code'])
        self.assertEqual(visible(tid)['review_id'],row['rule_review_id'])
        # Remove the matching signal so the LLM path exercises concurrent owner review.
        target_data=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99114,description='Synthetic unmatched purchase')
        self.import_file(target_data)
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');racing=str(cur.fetchone()[0])
        jid=queue(racing)
        def owner_during_inference(request):
            manual(racing)
            return {'category':'vervoer','confidence':.9}
        with connection(worker=True) as conn:step(conn,jid,{},owner_during_inference)
        with connection(worker=True) as conn:step(conn,jid,{},infer)
        self.assertEqual('MANUAL',visible(racing)['classification_source'])
        self.import_file(numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99115,description='Synthetic cancellation purchase'))
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');cancelled=str(cur.fetchone()[0])
        jid=queue(cancelled)
        def stop_during_inference(request):
            self.assertEqual(200,self.client.post('/api/v1/finance/categorization/'+jid+'/stop',json={}).status_code)
            return {'category':'vervoer','confidence':.9}
        with connection(worker=True) as conn:self.assertFalse(step(conn,jid,{},stop_during_inference))
        self.assertIsNone(visible(cancelled)['review_id'])
        # Queue endpoint is idempotent while open; stopping prevents any further publication.
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        first=self.client.post('/api/v1/finance/categorization',json={})
        self.assertEqual(200,first.status_code,first.text);jid=first.json()['job_id']
        self.assertEqual(jid,self.client.post('/api/v1/finance/categorization',json={}).json()['job_id'])
        self.assertEqual(200,self.client.post('/api/v1/finance/categorization/'+jid+'/stop',json={}).status_code)
        with connection(worker=True) as conn:self.assertFalse(step(conn,jid,{},infer))
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260925_add_finance_local_classification.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        for table in ('finance_categorization_targets','finance_categorization_results'):
            with self.assertRaises(psycopg2.Error):
                with self.admin.cursor() as cur:cur.execute('DELETE FROM finance.'+table)

    def test_90_overview_import_dates_survive_rollback_and_duplicates(self):
        from tests.test_finance_bank_references import numbered
        marker=str(uuid.uuid4())
        self.import_file(numbered(ref=marker,message=marker,n=98765))
        before=self.client.get('/api/v1/finance/data').json()
        batch=before['imports'][0]
        self.assertIsNotNone(batch['imported_at'])
        self.assertIsNone(batch['rolled_back_at'])
        self.assertEqual('2026-09-01',batch['last_transaction_date'])
        account=before['accounts'][-1]
        self.assertIn('2026-09',before['periods_by_account'][account['id']])
        self.import_file(numbered(ref=marker,message=marker+'-copy',n=98765))
        duplicate=self.client.get('/api/v1/finance/data').json()['imports'][0]
        self.assertEqual('2026-09-01',duplicate['last_transaction_date'])
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+duplicate['id']+'/rollback',json={'confirm':True}).status_code)
        after=next(b for b in self.client.get('/api/v1/finance/data').json()['imports'] if b['id']==duplicate['id'])
        self.assertIsNotNone(after['rolled_back_at'])
        self.assertEqual(duplicate['imported_at'],after['imported_at'])
        self.assertEqual('2026-09-01',after['last_transaction_date'])

    def test_00_upgrade_preserves_legacy_audit_and_replay(self):
        from core.finance.store import connection, import_bytes, event, ImportEventConflict
        # Rehearse on the empty integration schema, rolling back all fixture DDL and data.
        with connection(worker=True) as conn, conn.cursor() as cur:
            cur.execute('RESET ROLE')
            def migrate(folder):
                sql = Path('database/migrations',folder,'20261227_finance_event_audit.sql').read_text()
                cur.execute(sql.split('BEGIN;',1)[1].rsplit('COMMIT;',1)[0])
            migrate('rollback')
            import_bytes(conn,self.root/'legacy.xml',sample())
            cur.execute('''INSERT INTO finance.finance_review_events
                (transaction_id,actor,idempotency_key,payload_digest)
                SELECT id,'owner',gen_random_uuid(),repeat('a',64) FROM finance.finance_transactions''')
            cur.execute('''INSERT INTO finance.finance_duplicate_events
                (record_id,transaction_id,decision,actor,idempotency_key,payload_digest)
                SELECT record_id,id,'distinct','owner',gen_random_uuid(),repeat('b',64)
                FROM finance.finance_transactions''')
            cur.execute('SET CONSTRAINTS ALL IMMEDIATE')
            def snapshot():
                result = {}
                for table in ('finance_import_events','finance_review_events','finance_duplicate_events'):
                    cur.execute(f'SELECT * FROM finance.{table} ORDER BY id')
                    result[table] = cur.fetchall()
                return result
            before = snapshot()
            migrate('')
            after = snapshot()
            for table, rows in before.items():
                self.assertTrue(rows)
                self.assertEqual(len(rows), len(after[table]))
                for old,new in zip(rows,after[table]):
                    self.assertEqual(1,new['contract_version'])
                    self.assertEqual(old,{k:new[k] for k in old})
            cur.execute('SET LOCAL ROLE core_finance_ingest')
            batch = before['finance_import_events'][0]['batch_id']
            event(cur,batch,'imported',1)
            with self.assertRaises(ImportEventConflict):
                event(cur,batch,'imported',2)
            self.assertEqual(after,snapshot())
            conn.rollback()

    def test_01_parallel_replay_and_duplicate_multiplicity(self):
        source=sample(count=2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda name:self.import_file(source,name),['copy-a.xml','copy-b.xml']))
        self.assertEqual(1,sum(not r['replay'] for r in results))
        data=self.client.get('/api/v1/finance/data').json()
        self.assertEqual('2',data['totals']['total'])
        self.assertEqual('-24.68',data['totals']['net'])
        second=self.import_file(sample(message='new-download',count=2))
        self.assertEqual('partial',second['status']);self.assertEqual(2,second['unresolved'])
        self.assertEqual('2',self.client.get('/api/v1/finance/data').json()['totals']['total'])

    def test_01_replay_requires_identical_import_decision(self):
        from core.finance.store import connection, event, ImportEventConflict
        with self.admin.cursor() as cur:
            cur.execute("SELECT id FROM finance.v_import_status WHERE status='imported'")
            batch = cur.fetchone()[0]
        with connection(worker=True) as conn, conn.cursor() as cur:
            event(cur, batch, 'imported', 2)
            for change in (dict(records=3), dict(unresolved=1), dict(actor='owner'),
                           dict(reason='changed'), dict(status='partial'), dict(batch_id=str(uuid.uuid4()))):
                args = dict(batch_id=batch, status='imported', records=2, key=f'{batch}:imported')
                with self.subTest(change=change), self.assertRaisesRegex(ImportEventConflict, '^idempotency_conflict$'):
                    event(cur, **{**args, **change})
            cur.execute("SELECT contract_version,records,length(payload_digest) AS n FROM finance.finance_import_events WHERE status='imported'")
            self.assertEqual([dict(contract_version=2, records=2, n=64)], cur.fetchall())

    def test_02_review_and_rollback_keep_history_and_shared_evidence(self):
        data=self.client.get('/api/v1/finance/data').json();tid=data['transactions'][0]['id']
        request={'key':str(uuid.uuid4()),'category':'boodschappen','previous':None}
        endpoint='/api/v1/finance/transactions/'+tid+'/category'
        self.assertEqual(200,self.client.post(endpoint,json=request).status_code)
        self.assertEqual(200,self.client.post(endpoint,json=request).status_code)
        self.assertEqual(409,self.client.post(endpoint,json={**request,'category':'overig'}).status_code)
        self.assertEqual(409,self.client.post(endpoint,json={**request,'key':str(uuid.uuid4())}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT review_id FROM finance.v_transactions WHERE id=%s',(tid,))
            review_id = str(cur.fetchone()[0])
        def correct(category):
            return self.client.post(endpoint,json={'key':str(uuid.uuid4()),'previous':review_id,
                                                   'category':category}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual([200,409],sorted(pool.map(correct,('wonen','overig'))))
        pending=self.client.get('/api/v1/finance/unresolved').json()['records']
        # A conflicting import event must also undo the source link and duplicate decision.
        from core.finance.store import event, connection
        conflict_key = str(uuid.uuid4())
        with connection(worker=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM finance.v_import_status WHERE status='partial'")
            event(cur,cur.fetchone()['id'],'partial',2,2,key='review:'+conflict_key)
        response=self.client.post('/api/v1/finance/unresolved/'+pending[0]['id'],json={
            'key':conflict_key,'decision':'same','transaction_id':data['transactions'][0]['id']})
        self.assertEqual(409,response.status_code)
        self.assertEqual({'detail':'idempotency_conflict'},response.json())
        self.assertEqual(2,len(self.client.get('/api/v1/finance/unresolved').json()['records']))
        for i,r in enumerate(pending):
            self.assertEqual(200,self.client.post('/api/v1/finance/unresolved/'+r['id'],json={
                'key':str(uuid.uuid4()),'decision':'same','transaction_id':data['transactions'][i]['id']}).status_code)
        imports=self.client.get('/api/v1/finance/data').json()['imports']
        first=imports[-1]['id']
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+first+'/rollback',json={'confirm':True}).status_code)
        self.assertEqual('2',self.client.get('/api/v1/finance/data').json()['totals']['total'])
        self.assertTrue(self.import_file(sample(count=2))['replay'])
        second=imports[0]['id']
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+second+'/rollback',json={'confirm':True}).status_code)
        self.assertEqual('0',self.client.get('/api/v1/finance/data').json()['totals']['total'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions');self.assertEqual(2,cur.fetchone()[0])
            for table in ('finance_review_events', 'finance_duplicate_events'):
                cur.execute(f'''SELECT sequence_no, contract_version, length(payload_digest)
                                FROM finance.{table} ORDER BY sequence_no''')
                rows = cur.fetchall()
                self.assertTrue(rows)
                self.assertTrue(all(version == 2 and length == 64 for _,version,length in rows))
                self.assertEqual(len(rows), len({row[0] for row in rows}))

    def test_05_racing_import_decisions_keep_one_winner(self):
        from threading import Barrier
        from core.finance.store import connection, event, ImportEventConflict
        source = b'<synthetic-race/>'
        self.import_file(source)
        with self.admin.cursor() as cur:
            cur.execute("""SELECT b.id FROM finance.v_import_status b JOIN finance.finance_source_documents s
                ON s.id=b.source_id WHERE s.content_sha256=%s""",(hashlib.sha256(source).hexdigest(),))
            batch = cur.fetchone()[0]
        key = str(uuid.uuid4())
        barrier = Barrier(2)
        def write(reason):
            try:
                with connection(worker=True) as conn, conn.cursor() as cur:
                    barrier.wait(timeout=5)
                    event(cur, batch, 'rejected', reason=reason, key=key)
                return reason
            except ImportEventConflict:
                return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, ('first','second')))
        self.assertEqual(results.count('conflict'), 1)
        with self.admin.cursor() as cur:
            cur.execute('SELECT reason_code FROM finance.finance_import_events WHERE idempotency_key=%s',(key,))
            self.assertEqual([(next(x for x in results if x!='conflict'),)], cur.fetchall())

    def test_02_z_audit_rollback_refuses_history(self):
        import psycopg2
        with self.admin.cursor() as cur:
            try:
                with self.assertRaisesRegex(psycopg2.Error, 'finance_audit_history_present'):
                    cur.execute(Path('database/migrations/rollback/20261227_finance_event_audit.sql').read_text())
            finally:
                cur.execute('ROLLBACK')
            cur.execute('SELECT count(*) FROM finance.finance_import_events WHERE contract_version=2')
            self.assertGreater(cur.fetchone()[0],0)

    def test_03_sources_encrypted_and_api_locked(self):
        from fastapi.testclient import TestClient
        anonymous=TestClient(self.client.app)
        self.assertEqual(401,anonymous.get('/api/v1/finance/data').status_code)
        self.assertEqual(403,anonymous.post('/api/v1/finance/session',json={'code':'synthetic-access'}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT id,original_ciphertext FROM finance.finance_source_documents LIMIT 1')
            sid,value=cur.fetchone();self.assertNotIn('SYNTHETIC CANARY',value)
        self.assertEqual(401,anonymous.get('/api/v1/finance/sources/'+str(sid)).status_code)
        response=self.client.get('/api/v1/finance/sources/'+str(sid))
        self.assertEqual(sample(count=2),response.content)
        self.assertEqual('no-store',response.headers['cache-control'])

    def test_04_db_protection_and_populated_rollback(self):
        import psycopg2
        from core.finance.store import connection
        with connection(worker=True) as conn, conn.cursor() as cur:
            for table in ('finance_import_events','finance_review_events','finance_duplicate_events'):
                cur.execute("SELECT has_table_privilege(%s,'UPDATE,DELETE,TRUNCATE') AS mutable",
                            ('finance.'+table,))
                self.assertFalse(cur.fetchone()['mutable'])
        for statement in ['DELETE FROM finance.finance_transactions','UPDATE finance.finance_accounts SET private_data=\'x\'',
                          'TRUNCATE finance.finance_import_events']:
            with self.assertRaises(psycopg2.Error):
                with connection(worker=True) as conn,conn.cursor() as cur:cur.execute(statement)
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:
                cur.execute(Path('database/migrations/rollback/20260916_add_finance_mvp.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_source_documents');self.assertGreater(cur.fetchone()[0],0)

    def test_05_rejected_is_auditable_and_idempotent(self):
        source=sample().replace(NS.encode(),b'unsupported')
        result=self.import_file(source)
        self.assertEqual('rejected',result['status']);self.assertTrue(self.import_file(source)['replay'])

    def test_05_invalid_second_statement_rejects_whole_file_once(self):
        second = with_summary(sample(), b'<TtlNtries><NbOfNtries>2</NbOfNtries></TtlNtries>')
        source = sample(description='UNIQUE ATOMIC TEST').split(b'</Stmt>')[0] + b'</Stmt>' + second[second.index(b'<Stmt>'):]
        with self.admin.cursor() as cur:
            query = '''SELECT (SELECT count(*) FROM finance.finance_transactions),
                              (SELECT count(*) FROM finance.finance_import_records),
                              (SELECT count(*) FROM finance.finance_import_batches),
                              (SELECT count(*) FROM finance.finance_import_events)'''
            cur.execute(query)
            transactions, records, batches, events = cur.fetchone()
            self.assertEqual({'status':'rejected', 'reason_code':'entry_count_mismatch'}, self.import_file(source))
            self.assertEqual({'status':'rejected', 'replay':True}, self.import_file(source))
            cur.execute(query)
            self.assertEqual((transactions, records, batches+1, events+2), cur.fetchone())

    def test_06_failed_commit_publishes_nothing(self):
        from core.finance.store import connection,import_bytes
        with self.assertRaises(RuntimeError):
            with connection(worker=True) as conn:
                import_bytes(conn,self.root/'crash.xml',sample(description='SYNTHETIC UNIQUE CRASH'))
                raise RuntimeError('synthetic crash')
        result=self.import_file(sample(description='SYNTHETIC UNIQUE CRASH'))
        self.assertFalse(result['replay']);self.assertEqual('imported',result['status'])

    def test_07_admission_lock_and_source_constraints(self):
        import psycopg2
        from core.finance.store import connection,ADMISSION_LOCK
        with connection(worker=True) as first,connection(worker=True) as second:
            with first.cursor() as cur:cur.execute('SELECT pg_advisory_xact_lock(%s)',(ADMISSION_LOCK,))
            with second.cursor() as cur:
                cur.execute('SELECT pg_try_advisory_xact_lock(%s) AS acquired',(ADMISSION_LOCK,))
                self.assertFalse(cur.fetchone()['acquired'])
        with self.assertRaises(psycopg2.Error):
            with connection(worker=True) as conn,conn.cursor() as cur:
                cur.execute('''INSERT INTO finance.finance_transactions(record_id,account_id,booking_date,amount,currency,fingerprint,private_data)
                    SELECT r.id,r.account_id,'2026-09-01',1,'EUR',r.fingerprint,r.private_data FROM finance.finance_import_records r
                    WHERE NOT EXISTS(SELECT 1 FROM finance.finance_transactions t WHERE t.record_id=r.id) LIMIT 1''')


    def test_08_sorting_covers_all_pages_and_validates_input(self):
        template=sample().decode().replace('2026-09-01','2026-08-01')
        start,end=template.index('<Ntry>'),template.index('</Ntry>')+len('</Ntry>')
        entries=[]
        for i in range(105):
            entry=template[start:end].replace('12.34',str(i+1)+'.00')
            entry=entry.replace('SYNTHETIC CANARY',f'Sorting {104-i:03d}')
            entry=entry.replace('Synthetische winkel',f'Synthetic party {i:03d}')
            entries.append(entry)
        self.import_file((template[:start]+''.join(entries)+template[end:]).encode())
        from decimal import Decimal
        for field in ('booking_date','amount','counterparty','description','category'):
            for direction in ('asc','desc'):
                responses=[self.client.get(f'/api/v1/finance/data?month=2026-08&sort={field}&direction={direction}&page={page}') for page in (0,1)]
                self.assertTrue(all(r.status_code==200 for r in responses))
                rows=[row for response in responses for row in response.json()['transactions']]
                self.assertEqual(105,len(rows));self.assertEqual(105,len({r['id'] for r in rows}))
                categories={c['code']:c['label'] for c in responses[0].json()['categories']}
                values=[Decimal(r['amount']) if field=='amount' else
                    (categories.get(r['category_code'],'Nog te categoriseren') if field=='category' else r[field]).casefold() for r in rows]
                self.assertEqual(sorted(values,reverse=direction=='desc'),values)
                if field=='booking_date':
                    self.assertEqual([Decimal(-i) for i in range(1,106)],[Decimal(r['amount']) for r in rows])
        for query in ('sort=amount;DROP TABLE finance.finance_transactions','direction=desc nulls first'):
            self.assertEqual(422,self.client.get('/api/v1/finance/data',params=dict([query.split('=',1)])).status_code)


    def test_09_date_ties_follow_source_and_numeric_statement_order(self):
        from decimal import Decimal
        template=sample().decode().replace('2026-09-01','2026-07-01')
        start,end=template.index('<Stmt>'),template.index('</Stmt>')+len('</Stmt>')
        statements=[template[start:end].replace('12.34',f'{i}.00') for i in range(1,13)]
        self.import_file((template[:start]+''.join(statements)+template[end:]).encode(),'z-first.xml')
        self.import_file(template.replace('12.34','99.00').encode(),'a-second.xml')
        self.import_file(template.replace('2026-07-01','2026-07-02').replace('12.34','100.00').encode(),'next-day.xml')
        source_order=[Decimal(-i) for i in range(1,13)]+[Decimal(-99)]
        for direction in ('asc','desc'):
            response=self.client.get(f'/api/v1/finance/data?month=2026-07&sort=booking_date&direction={direction}')
            self.assertEqual(200,response.status_code)
            expected=source_order+[Decimal(-100)] if direction=='asc' else [Decimal(-100)]+source_order
            self.assertEqual(expected,[Decimal(r['amount']) for r in response.json()['transactions']])


    def test_10_account_names_are_private_auditable_and_survive_reimport(self):
        import psycopg2
        from core.finance.store import connection
        account=self.client.get('/api/v1/finance/data').json()['accounts'][0]
        aid=account['id']; endpoint='/api/v1/finance/accounts/'+aid+'/name'
        payload={'name':'SYNTHETIC PRIVATE LABEL','previous':None,'key':str(uuid.uuid4())}
        self.assertEqual(200,self.client.post(endpoint,json=payload).status_code)
        self.assertEqual(200,self.client.post(endpoint,json=payload).status_code)
        self.assertEqual(409,self.client.post(endpoint,json={**payload,'name':'different'}).status_code)
        renamed=self.client.get('/api/v1/finance/data').json()['accounts'][0]
        self.assertEqual(payload['name'],renamed['display_name'])
        self.assertIn(IBAN[-4:],renamed['label']);self.assertNotIn(IBAN,renamed['label'])
        self.assertNotIn('iban',renamed)
        self.assertEqual(409,self.client.post(endpoint,json={**payload,'key':str(uuid.uuid4())}).status_code)
        self.import_file(sample(count=2),'name-replay.xml')
        self.assertEqual(payload['name'],self.client.get('/api/v1/finance/data').json()['accounts'][0]['display_name'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT private_data FROM finance.finance_account_name_events WHERE account_id=%s',(aid,))
            history=cur.fetchall();self.assertEqual(1,len(history));self.assertNotIn(payload['name'],history[0][0])
        clear={'name':'','previous':renamed['name_event_id'],'key':str(uuid.uuid4())}
        self.assertEqual(200,self.client.post(endpoint,json=clear).status_code)
        restored=self.client.get('/api/v1/finance/data').json()['accounts'][0]
        self.assertIsNone(restored['display_name']);self.assertEqual(account['label'],restored['label'])
        for sql in ["UPDATE finance.finance_account_name_events SET actor='changed'",
                    'DELETE FROM finance.finance_account_name_events','TRUNCATE finance.finance_account_name_events']:
            with self.assertRaises(psycopg2.Error):
                with connection() as conn,conn.cursor() as cur:cur.execute(sql)
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:
                cur.execute(Path('database/migrations/rollback/20260916_add_finance_account_names.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_account_name_events WHERE account_id=%s',(aid,))
            self.assertEqual(2,cur.fetchone()[0])

    def test_11_account_name_access_validation_and_concurrent_review(self):
        from fastapi.testclient import TestClient
        from core.finance.crypto import encrypt,fingerprint
        with self.admin.cursor() as cur:
            cur.execute("""INSERT INTO finance.finance_accounts(identity_key,private_data)
                VALUES (%s,%s) RETURNING id""",(fingerprint('account-v1','synthetic-other'),encrypt({'iban':IBAN,'label':'Synthetic other'})))
            aid=str(cur.fetchone()[0])
        endpoint='/api/v1/finance/accounts/'+aid+'/name'
        payload={'name':'Synthetic concurrent','previous':None,'key':str(uuid.uuid4())}
        anonymous=TestClient(self.client.app)
        self.assertEqual(401,anonymous.post(endpoint,json=payload,headers={'Origin':'http://testserver'}).status_code)
        self.assertEqual(403,self.client.post(endpoint,json=payload,headers={'Origin':'http://other.invalid'}).status_code)
        for value in [None,{},'x'*81,'line\nbreak','hidden\u202ename']:
            self.assertEqual(422,self.client.post(endpoint,json={**payload,'name':value}).status_code)
        self.assertEqual(404,self.client.post('/api/v1/finance/accounts/'+str(uuid.uuid4())+'/name',json=payload).status_code)
        def submit(key):
            client=TestClient(self.client.app);client.cookies.update(self.client.cookies)
            return client.post(endpoint,json={**payload,'key':key},headers={'Origin':'http://testserver'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses=list(pool.map(submit,[str(uuid.uuid4()),str(uuid.uuid4())]))
        self.assertEqual([200,409],sorted(statuses))



    def test_12_year_and_inclusive_date_range(self):
        template=sample(description='SYNTHETIC PERIOD').decode()
        start,end=template.index('<Ntry>'),template.index('</Ntry>')+len('</Ntry>')
        dates=['2023-12-31','2024-01-01','2024-02-28','2024-02-29','2024-03-01','2024-12-31','2025-01-01']
        entries=[template[start:end].replace('2026-09-01',day).replace('12.34',f'{i}.00') for i,day in enumerate(dates,1)]
        self.import_file((template[:start]+''.join(entries)+template[end:]).encode())
        for params,count,net in [({'year':'2024'},5,'-20.00'),({'month':'2024-02'},2,'-7.00'),
            ({'date_from':'2024-02-28','date_to':'2024-03-01'},3,'-12.00'),
            ({'date_from':'2024-02-29','date_to':'2024-02-29'},1,'-4.00'),
            ({'date_from':'2023-12-31','date_to':'2024-01-01'},2,'-3.00')]:
            response=self.client.get('/api/v1/finance/data',params=params)
            self.assertEqual(200,response.status_code);data=response.json()
            self.assertEqual(count,len(data['transactions']));self.assertEqual(str(count),data['totals']['total'])
            self.assertEqual(net,data['totals']['net']);self.assertIn('2024',data['years'])
        empty=self.client.get('/api/v1/finance/data?year=2027').json()
        self.assertEqual('0',empty['totals']['total']);self.assertEqual([],empty['transactions'])
        for params in [{'year':'2024','month':'2024-01'},{'year':'0000'},{'date_from':'2024-01-01'},
            {'date_from':'2024-03-01','date_to':'2024-02-28'},{'year':'20xx'},
            {'date_from':'2023-02-29','date_to':'2023-03-01'},
            {'month':'2024-01','date_from':'2024-01-01','date_to':'2024-01-02'}]:
            self.assertEqual(422,self.client.get('/api/v1/finance/data',params=params).status_code)

    def test_13_period_filter_combines_with_account_sort_and_pages(self):
        template=sample(description='SYNTHETIC PERIOD PAGING').decode().replace('2026-09-01','2021-01-01')
        start,end=template.index('<Ntry>'),template.index('</Ntry>')+len('</Ntry>')
        entries=[template[start:end].replace('12.34',f'{i}.00') for i in range(1,106)]
        self.import_file((template[:start]+''.join(entries)+template[end:]).encode())
        aid=self.client.get('/api/v1/finance/data?year=2021').json()['transactions'][0]['account_id']
        for period in [{'year':'2021'},{'date_from':'2021-01-01','date_to':'2021-01-01'}]:
            rows=[]
            for page in (0,1):
                result=self.client.get('/api/v1/finance/data',params={**period,'account':aid,
                    'category':'uncategorized','sort':'amount','direction':'asc','page':page}).json()
                self.assertEqual('105',result['totals']['total']);rows.extend(result['transactions'])
            self.assertEqual(105,len({r['id'] for r in rows}))
            self.assertEqual([f'{-i}.00' for i in range(105,0,-1)],[r['amount'] for r in rows])


    def test_14_local_proposals_require_confirmation_and_preserve_evidence(self):
        def add(name,credit=False):
            data=sample(description=name).replace(b'2026-09-01',b'2020-01-01').replace(b'Synthetische winkel',b'')
            if credit:data=data.replace(b'<CdtDbtInd>DBIT',b'<CdtDbtInd>CRDT')
            self.import_file(data)
        for name in ('OVpay seed TEST001','www.ovpay02.01.2020 TEST002','MCC:4111 Apple Pay TEST003','OVpay existing TEST004'):
            add(name)
        add('OVpay credit TEST005',credit=True)
        rows=self.client.get('/api/v1/finance/data?year=2020').json()['transactions']
        seed=next(r for r in rows if r['description'].startswith('OVpay seed'))
        target=next(r for r in rows if r['description'].startswith('www.ovpay'))
        existing=next(r for r in rows if r['description'].startswith('OVpay existing'))
        for row in (seed,existing):
            self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+row['id']+'/category',
                json={'category':'vervoer','previous':None,'key':str(uuid.uuid4())}).status_code)
        route='/api/v1/finance/transactions/'+seed['id']+'/suggestions'
        response=self.client.get(route);self.assertEqual(200,response.status_code);proposal=response.json()
        self.assertEqual('ovpay',proposal['reason']);self.assertEqual('vervoer',proposal['category_code'])
        self.assertEqual([target['id']],[r['id'] for r in proposal['transactions']])
        self.assertEqual(1,proposal['total'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id=%s',(target['id'],))
            self.assertEqual(0,cur.fetchone()[0])
        payload={'seed_transaction_id':seed['id'],'seed_review_id':proposal['seed_review_id'],
                 'previous':None,'key':str(uuid.uuid4())}
        accept='/api/v1/finance/transactions/'+target['id']+'/suggestion'
        self.assertEqual(200,self.client.post(accept,json=payload).status_code)
        self.assertEqual(200,self.client.post(accept,json=payload).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT category_code,source_review_id,suggestion_method FROM finance.finance_review_events WHERE transaction_id=%s',(target['id'],))
            events=cur.fetchall();self.assertEqual(1,len(events));self.assertEqual('vervoer',events[0][0])
            self.assertEqual(proposal['seed_review_id'],str(events[0][1]));self.assertEqual('local-merchant-v4',events[0][2])
        self.assertEqual(0,self.client.get(route).json()['total'])
        inherited=self.client.get('/api/v1/finance/transactions/'+target['id']+'/suggestions')
        self.assertEqual(200,inherited.status_code)
        self.assertTrue(inherited.json()['from_original_example'])
        self.assertEqual(seed['id'],inherited.json()['seed_transaction_id'])
        self.assertEqual(proposal['seed_review_id'],inherited.json()['seed_review_id'])

    def test_15_stale_conflicting_and_unauthorized_proposals(self):
        from fastapi.testclient import TestClient
        data=sample(description='OVpay later TEST006').replace(b'2026-09-01',b'2020-01-02').replace(b'Synthetische winkel',b'')
        self.import_file(data)
        rows=self.client.get('/api/v1/finance/data?year=2020').json()['transactions']
        seed=next(r for r in rows if r['description'].startswith('OVpay seed'))
        target=next(r for r in rows if r['description'].startswith('OVpay later'))
        route='/api/v1/finance/transactions/'+seed['id']+'/suggestions'
        proposal=self.client.get(route).json()
        self.assertEqual(401,TestClient(self.client.app).get(route).status_code)
        payload={'seed_transaction_id':seed['id'],'seed_review_id':proposal['seed_review_id'],'previous':None,'key':str(uuid.uuid4())}
        accept='/api/v1/finance/transactions/'+target['id']+'/suggestion'
        self.assertEqual(403,self.client.post(accept,json=payload,headers={'Origin':'http://other.invalid'}).status_code)
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+seed['id']+'/category',
            json={'category':'overig','previous':seed['review_id'],'key':str(uuid.uuid4())}).status_code)
        inherited=next(r for r in rows if r['description'].startswith('www.ovpay'))
        invalid=self.client.get('/api/v1/finance/transactions/'+inherited['id']+'/suggestions')
        self.assertEqual(409,invalid.status_code)
        self.assertEqual('suggestion_example_changed',invalid.json()['detail'])
        self.assertEqual('conflicting_examples',self.client.get(route).json()['reason'])
        self.assertEqual(0,self.client.get(route).json()['total'])
        self.assertEqual(409,self.client.post(accept,json=payload).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT category_code FROM finance.v_transactions WHERE id=%s',(target['id'],))
            self.assertIsNone(cur.fetchone()[0])
        latest=next(r for r in self.client.get('/api/v1/finance/data?year=2020').json()['transactions'] if r['id']==seed['id'])
        self.client.post('/api/v1/finance/transactions/'+seed['id']+'/category',
            json={'category':'vervoer','previous':latest['review_id'],'key':str(uuid.uuid4())})
        proposal=self.client.get(route).json();payload['seed_review_id']=proposal['seed_review_id']
        def submit(key):
            client=TestClient(self.client.app);client.cookies.update(self.client.cookies)
            return client.post(accept,json={**payload,'key':key},headers={'Origin':'http://testserver'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(submit,[str(uuid.uuid4()),str(uuid.uuid4())]))
        self.assertEqual([200,409],sorted(results))

    def test_16_suggestion_audit_rollback_refuses_history_and_inactive_source(self):
        import psycopg2
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:
                cur.execute(Path('database/migrations/rollback/20260917_add_finance_suggestion_audit.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        rows=self.client.get('/api/v1/finance/data?year=2020').json()['transactions']
        seed=next(r for r in rows if r['description'].startswith('OVpay seed'))
        sources=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/sources').json()['sources']
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+sources[0]['batch_id']+'/rollback',json={'confirm':True}).status_code)
        self.assertEqual(409,self.client.get('/api/v1/finance/transactions/'+seed['id']+'/suggestions').status_code)


    def test_17_bulk_selection_atomic_idempotent_and_audited(self):
        for name in ('bulk seed','bulk one','bulk two','bulk untouched'):
            data=sample(description=name).replace(b'2026-09-01',b'2019-01-01').replace(b'Synthetische winkel',b'Synthetic bulk merchant')
            data=data.replace(b'</RltdPties>',b'<CdtrAcct><Id><IBAN>NL91ABNA0417164300</IBAN></Id></CdtrAcct></RltdPties>')
            self.import_file(data)
        rows=self.client.get('/api/v1/finance/data?year=2019').json()['transactions']
        seed=next(r for r in rows if r['description']=='bulk seed')
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+seed['id']+'/category',
            json={'category':'vervoer','previous':None,'key':str(uuid.uuid4())}).status_code)
        proposal=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/suggestions').json()
        targets=proposal['transactions'];self.assertEqual(3,len(targets))
        payload={'seed_transaction_id':seed['id'],'seed_review_id':proposal['seed_review_id'],
                 'key':str(uuid.uuid4()),'items':[{'id':t['id'],'previous':t['review_id']} for t in targets[:2]]}
        route='/api/v1/finance/suggestions/approve'
        from fastapi.testclient import TestClient
        self.assertEqual(401,TestClient(self.client.app).post(route,json=payload,headers={'Origin':'http://testserver'}).status_code)
        self.assertEqual(403,self.client.post(route,json=payload,headers={'Origin':'http://other.invalid'}).status_code)
        for items in ([],payload['items']*26,[payload['items'][0]]*2):
            self.assertEqual(422,self.client.post(route,json={**payload,'items':items}).status_code)
        stale={**payload,'items':[payload['items'][0],{**payload['items'][1],'previous':str(uuid.uuid4())}]}
        self.assertEqual(409,self.client.post(route,json=stale).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id IN (%s,%s)',tuple(t['id'] for t in targets[:2]))
            self.assertEqual(0,cur.fetchone()[0])
        for _ in range(2):
            response=self.client.post(route,json=payload);self.assertEqual(200,response.status_code);self.assertEqual(2,response.json()['count'])
        self.assertEqual(409,self.client.post(route,json={**payload,'items':payload['items'][:1]}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT transaction_id,source_review_id,suggestion_method FROM finance.finance_review_events WHERE transaction_id IN (%s,%s,%s)',tuple(t['id'] for t in targets))
            events=cur.fetchall();self.assertEqual(2,len(events))
            self.assertEqual({t['id'] for t in targets[:2]},{str(e[0]) for e in events})
            self.assertTrue(all(str(e[1])==proposal['seed_review_id'] and e[2]=='local-merchant-v4' for e in events))
        # A categorized target invalidates the entire new selection, including an untouched target.
        mixed={**payload,'key':str(uuid.uuid4()),'items':[payload['items'][0],{'id':targets[2]['id'],'previous':None}]}
        self.assertEqual(409,self.client.post(route,json=mixed).status_code)
        remaining=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/suggestions').json()
        self.assertEqual([targets[2]['id']],[t['id'] for t in remaining['transactions']])


    def test_18_classification_taxonomy_merchants_and_meaning(self):
        from fastapi.testclient import TestClient
        names=('SHELL STATION 1234 SYNTHETIC','SHELL STATION 9876 SYNTHETIC','Synthetic transfer','Synthetic unknown')
        for name in names:
            self.import_file(sample(description=name,amount='500.00').replace(b'2026-09-01',b'2018-01-01'))
        data=self.client.get('/api/v1/finance/data?year=2018').json()
        self.assertEqual(9,len(data['transaction_types']))
        roots=[c for c in data['categories'] if c['parent_id'] is None]
        self.assertEqual(18,len(roots));self.assertGreater(len(data['categories']),110)
        rows={r['description']:r for r in data['transactions']}
        seed=rows[names[0]];target=rows[names[1]];transfer=rows[names[2]]
        self.assertEqual('UNKNOWN',seed['transaction_type']);self.assertEqual('Shell',seed['merchant_suggestion'])
        route='/api/v1/finance/transactions/'+seed['id']+'/classification'
        payload={'transaction_type':'EXPENSE','category':'vervoer','subcategory':'vervoer_brandstof',
                 'merchant':'  Shell  ','previous':None,'key':str(uuid.uuid4())}
        self.assertEqual(401,TestClient(self.client.app).post(route,json=payload,headers={'Origin':'http://testserver'}).status_code)
        self.assertEqual(403,self.client.post(route,json=payload,headers={'Origin':'http://other.invalid'}).status_code)
        for invalid in ({'subcategory':'boodschappen_supermarkt'},{'category':'vervoer_brandstof'},
                        {'transaction_type':'BOGUS'},{'merchant':'x'*121},{'merchant':'bad\nname'}):
            self.assertEqual(422,self.client.post(route,json={**payload,**invalid}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT private_data FROM finance.finance_transactions WHERE id=%s',(seed['id'],));raw=cur.fetchone()[0]
        for _ in range(2):self.assertEqual(200,self.client.post(route,json=payload).status_code)
        self.assertEqual(409,self.client.post(route,json={**payload,'transaction_type':'TRANSFER'}).status_code)
        self.assertEqual(409,self.client.post(route,json={**payload,'key':str(uuid.uuid4())}).status_code)
        proposal=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/suggestions').json()
        self.assertEqual('merchant_marker',proposal['reason'])
        self.assertEqual([target['id']],[r['id'] for r in proposal['transactions']])
        self.assertEqual('vervoer_brandstof',proposal['classification']['subcategory_code'])
        self.assertEqual('Shell',proposal['classification']['merchant'])
        accept={'seed_transaction_id':seed['id'],'seed_review_id':proposal['seed_review_id'],
                'items':[{'id':target['id'],'previous':None}],'key':str(uuid.uuid4())}
        self.assertEqual(200,self.client.post('/api/v1/finance/suggestions/approve',json=accept).status_code)
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+transfer['id']+'/classification',json={
            'transaction_type':'TRANSFER','category':'overboekingen','subcategory':'overboekingen_eigen_rekening',
            'merchant':'','previous':None,'key':str(uuid.uuid4())}).status_code)
        data=self.client.get('/api/v1/finance/data?year=2018').json()
        self.assertEqual('1000.00',data['totals']['expenses']);self.assertEqual('500.00',data['totals']['transfer_out'])
        self.assertEqual('-2000.00',data['totals']['debits']);self.assertEqual('1',data['totals']['unknown_type'])
        filtered=self.client.get('/api/v1/finance/data?year=2018&transaction_type=EXPENSE&subcategory=vervoer_brandstof').json()
        self.assertEqual('2',filtered['totals']['total'])
        approved=next(r for r in data['transactions'] if r['id']==target['id'])
        self.assertEqual('MERCHANT',approved['classification_source']);self.assertTrue(approved['confirmed'])
        self.assertIsNone(approved['confidence']);self.assertEqual('Shell',approved['merchant'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT private_data FROM finance.finance_transactions WHERE id=%s',(seed['id'],));self.assertEqual(raw,cur.fetchone()[0])
            cur.execute('SELECT private_data FROM finance.finance_counterparties WHERE id=%s',(approved['merchant_id'],));self.assertNotIn('Shell',cur.fetchone()[0])
        history=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/classifications').json()['events']
        self.assertEqual(1,len(history));self.assertEqual('MANUAL',history[0]['classification_source'])
        self.assertNotIn('payload_digest',history[0])

    def test_19_manual_priority_unknown_and_conflicting_examples(self):
        from core.finance.store import connection
        import psycopg2
        rows=self.client.get('/api/v1/finance/data?year=2018').json()['transactions']
        seed=next(r for r in rows if r['description'].startswith('SHELL STATION 1234'))
        route='/api/v1/finance/transactions/'+seed['id']+'/classification'
        # A future classifier proposal remains audit-only and cannot displace a manual classification.
        with connection() as conn,conn.cursor() as cur:
            cur.execute("""INSERT INTO finance.finance_review_events(transaction_id,category_code,transaction_type,
                classification_source,confidence,confirmed,supersedes_event_id,actor,idempotency_key,payload_digest,model_version)
                VALUES (%s,'overig','UNKNOWN','AI',0.97,false,%s,'synthetic-classifier',%s,'synthetic','future-test') RETURNING id""",
                (seed['id'],seed['review_id'],str(uuid.uuid4())))
            pending=cur.fetchone()['id']
        current=next(r for r in self.client.get('/api/v1/finance/data?year=2018').json()['transactions'] if r['id']==seed['id'])
        self.assertEqual(seed['review_id'],current['review_id']);self.assertEqual('EXPENSE',current['transaction_type'])
        with self.assertRaises(psycopg2.Error):
            with connection() as conn,conn.cursor() as cur:
                cur.execute("""INSERT INTO finance.finance_review_events(transaction_id,category_code,transaction_type,
                    classification_source,confirmed,supersedes_event_id,actor,idempotency_key,payload_digest)
                    VALUES (%s,'overig','UNKNOWN','RULE',true,%s,'synthetic',%s,'synthetic')""",
                    (seed['id'],str(pending),str(uuid.uuid4())))
        corrected={'transaction_type':'CORRECTION','category':'vervoer','subcategory':'vervoer_brandstof',
                   'merchant':'Shell','previous':seed['review_id'],'key':str(uuid.uuid4())}
        self.assertEqual(200,self.client.post(route,json=corrected).status_code)
        history=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/classifications').json()['events']
        self.assertEqual(3,len(history));self.assertEqual(str(pending),history[0]['supersedes_event_id'])
        self.assertEqual('MANUAL',history[0]['classification_source'])
        # A manual UNKNOWN is a deliberate review, not permission for automatic rewriting.
        unknown=next(r for r in rows if r['description']=='Synthetic unknown')
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+unknown['id']+'/classification',json={
            'transaction_type':'UNKNOWN','category':None,'subcategory':None,'merchant':'','previous':None,'key':str(uuid.uuid4())}).status_code)
        # Two manual examples for the same recognized merchant disagree on accounting meaning.
        target=next(r for r in rows if r['description'].startswith('SHELL STATION 9876'))
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+target['id']+'/classification',json={
            **corrected,'transaction_type':'EXPENSE','previous':target['review_id'],'key':str(uuid.uuid4())}).status_code)
        proposal=self.client.get('/api/v1/finance/transactions/'+seed['id']+'/suggestions').json()
        self.assertEqual('conflicting_examples',proposal['reason']);self.assertEqual(0,proposal['total'])
        # A historical category-only review remains UNKNOWN, without inventing a type.
        legacy_source=sample(description='Legacy category only').replace(b'2026-09-01',b'2017-01-01')
        self.import_file(legacy_source)
        legacy=self.client.get('/api/v1/finance/data?year=2017').json()['transactions'][0]
        with connection() as conn,conn.cursor() as cur:
            cur.execute("""INSERT INTO finance.finance_review_events(transaction_id,category_code,actor,idempotency_key,payload_digest)
                VALUES (%s,'vervoer','owner',%s,'legacy-synthetic')""",(legacy['id'],str(uuid.uuid4())))
        legacy=self.client.get('/api/v1/finance/data?year=2017').json()['transactions'][0]
        self.assertEqual('UNKNOWN',legacy['transaction_type']);self.assertEqual('vervoer',legacy['category_code'])
        from core.finance.classification import conflicts
        self.assertFalse(conflicts({**legacy,'legacy_classification':True},{**legacy,'transaction_type':'EXPENSE'}))
        self.assertTrue(conflicts({**legacy,'legacy_classification':False},{**legacy,'transaction_type':'EXPENSE'}))


    def test_20_taxonomy_constraints_audit_and_safe_rollback(self):
        import psycopg2
        with self.admin.cursor() as cur:
            cur.execute("SELECT id FROM finance.finance_categories WHERE code='vervoer'");parent=cur.fetchone()[0]
            cur.execute("UPDATE finance.finance_categories SET name='Transport',sort_order=99 WHERE code='vervoer'")
            cur.execute('SELECT count(*) FROM finance.finance_category_events WHERE category_id=%s',(parent,));self.assertEqual(1,cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM finance.v_transactions WHERE category_code='vervoer'");self.assertGreater(cur.fetchone()[0],0)
        for statement in (
            "UPDATE finance.finance_categories SET parent_id=id WHERE code='vervoer'",
            "UPDATE finance.finance_categories SET code='new-code' WHERE code='vervoer'",
            "DELETE FROM finance.finance_categories WHERE code='vervoer'",
            "UPDATE finance.finance_categories SET parent_id=(SELECT id FROM finance.finance_categories WHERE code='vervoer_brandstof') WHERE code='wonen'",
            "DELETE FROM finance.finance_category_events"):
            with self.assertRaises(psycopg2.Error):
                with self.admin.cursor() as cur:cur.execute(statement)
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_categories SET active=false WHERE code='vervoer_brandstof'")
        row=next(r for r in self.client.get('/api/v1/finance/data?year=2018').json()['transactions'] if r['description'].startswith('SHELL STATION 1234'))
        self.assertEqual('vervoer_brandstof',row['subcategory_code'])
        invalid={'transaction_type':'EXPENSE','category':'vervoer','subcategory':'vervoer_brandstof',
                 'merchant':'Shell','previous':row['review_id'],'key':str(uuid.uuid4())}
        self.assertEqual(422,self.client.post('/api/v1/finance/transactions/'+row['id']+'/classification',json=invalid).status_code)
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260918_add_finance_classification.sql').read_text(encoding='utf-8'))
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        self.assertEqual(200,self.client.get('/api/v1/finance/data?year=2018').status_code)


    def test_21_group_creation_rename_privacy_and_access(self):
        from fastapi.testclient import TestClient
        initial=self.client.get('/api/v1/finance/account-management')
        self.assertEqual(200,initial.status_code);self.assertEqual('no-store',initial.headers['cache-control'])
        self.assertEqual([],initial.json()['groups'])
        self.assertTrue(all(a['group_id'] is None and a['relationship']=='UNASSIGNED' for a in initial.json()['accounts']))
        anonymous=TestClient(self.client.app)
        self.assertEqual(401,anonymous.get('/api/v1/finance/account-management').status_code)
        route='/api/v1/finance/wealth-groups';payload={'name':'Synthetic private','key':str(uuid.uuid4())}
        self.assertEqual(401,anonymous.post(route,json=payload,headers={'Origin':'http://testserver'}).status_code)
        self.assertEqual(403,self.client.post(route,json=payload,headers={'Origin':'http://other.invalid'}).status_code)
        for name in ('', 'x'*81, 'bad\nname', None):
            self.assertEqual(422,self.client.post(route,json={**payload,'name':name}).status_code)
        result=self.client.post(route,json=payload);self.assertEqual(200,result.status_code)
        gid=result.json()['group_id'];self.assertEqual(gid,self.client.post(route,json=payload).json()['group_id'])
        self.assertEqual(409,self.client.post(route,json={**payload,'name':'Changed request'}).status_code)
        g=self.client.get('/api/v1/finance/account-management').json()['groups'][0]
        change={'name':'Synthetic private renamed','previous':g['event_id'],'key':str(uuid.uuid4())}
        for _ in range(2):self.assertEqual(200,self.client.post(route+'/'+gid+'/name',json=change).status_code)
        self.assertEqual(409,self.client.post(route+'/'+gid+'/name',json={**change,'key':str(uuid.uuid4())}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT private_data FROM finance.finance_wealth_group_events WHERE group_id=%s',(gid,))
            names=cur.fetchall();self.assertEqual(2,len(names));self.assertTrue(all('Synthetic' not in n[0] for n in names))

    def test_22_account_management_and_consistent_filters(self):
        # Valid but wholly fabricated IBANs; never use real account data in fixtures.
        def iban(n):
            bban='TEST'+str(n).zfill(10)
            numeric=''.join(str(ord(c)-55) if c.isalpha() else c for c in bban+'NL00')
            return 'NL'+str(98-int(numeric)%97).zfill(2)+bban
        ibans=[iban(i) for i in range(1,6)]
        entries=[(0,'group seed',1),(0,'group candidate',1),(1,'group savings',0),(1,'group self',1),
                 (2,'group joint',1),(3,'group child',1),(4,'group unassigned',1)]
        for index,description,counter in entries:
            xml=sample(description=description,amount='10.00').replace(IBAN.encode(),ibans[index].encode()).replace(b'2026-09-01',b'2016-01-01')
            xml=xml.replace(b'Synthetische winkel',b'Synthetic managed transfer').replace(b'</RltdPties>',
                ('<CdtrAcct><Id><IBAN>'+ibans[counter]+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
            self.import_file(xml)
        rows={r['description']:r for r in self.client.get('/api/v1/finance/data?year=2016').json()['transactions']}
        type(self).group_rows=rows
        private=self.client.get('/api/v1/finance/account-management').json()['groups'][0]['id']
        joint=self.client.post('/api/v1/finance/wealth-groups',json={'name':'Synthetic joint','key':str(uuid.uuid4())}).json()['group_id']
        child=self.client.post('/api/v1/finance/wealth-groups',json={'name':'Synthetic child','key':str(uuid.uuid4())}).json()['group_id']
        type(self).group_ids=(private,joint,child)
        for desc,gid,relation in [('group seed',private,'OWN'),('group savings',private,'OWN'),('group joint',joint,'JOINT'),('group child',child,'MANAGED')]:
            aid=rows[desc]['account_id'];a=next(a for a in self.client.get('/api/v1/finance/account-management').json()['accounts'] if a['id']==aid)
            payload={'group_id':gid,'relationship':relation,'name':'Synthetic '+desc,'previous':a['group_event_id'],
                     'previous_name':a['name_event_id'],'key':str(uuid.uuid4())}
            route='/api/v1/finance/accounts/'+aid+'/management'
            self.assertEqual(422,self.client.post(route,json={**payload,'relationship':'UNASSIGNED'}).status_code)
            self.assertEqual(422,self.client.post(route,json={**payload,'group_id':None}).status_code)
            self.assertEqual(422,self.client.post(route,json={**payload,'group_id':str(uuid.uuid4())}).status_code)
            for _ in range(2):self.assertEqual(200,self.client.post(route,json=payload).status_code)
            self.assertEqual(409,self.client.post(route,json={**payload,'name':'Changed same key'}).status_code)
            with self.admin.cursor() as cur:
                cur.execute('SELECT count(*) FROM finance.finance_account_group_events WHERE account_id=%s',(aid,));self.assertEqual(1,cur.fetchone()[0])
                cur.execute('SELECT private_data FROM finance.finance_account_name_events WHERE account_id=%s',(aid,));self.assertNotIn('Synthetic',cur.fetchone()[0])
        for group,total in [(private,'4'),(joint,'1'),(child,'1'),('unassigned','1')]:
            for sort in ('amount','description'):
                data=self.client.get('/api/v1/finance/data',params={'year':'2016','group':group,'sort':sort}).json()
                self.assertEqual(total,data['totals']['total']);self.assertEqual(-10*int(total),float(data['totals']['debits']))
                self.assertEqual(int(total),len(data['transactions']))
                self.assertTrue(all(a['group_id']==group for a in data['accounts']) if group!='unassigned' else all(a['group_id'] is None for a in data['accounts']))
        incompatible=self.client.get('/api/v1/finance/data',params={'year':'2016','group':private,'account':rows['group child']['account_id']}).json()
        self.assertEqual('0',incompatible['totals']['total']);self.assertEqual([],incompatible['transactions'])
        self.assertEqual(200,self.client.get('/api/v1/finance/data',params={'group':private.upper()}).status_code)
        self.assertEqual(404,self.client.get('/api/v1/finance/data',params={'group':str(uuid.uuid4())}).status_code)
        aid=rows['group seed']['account_id']
        history=self.client.get('/api/v1/finance/accounts/'+aid+'/management-history').json()['events']
        self.assertEqual(1,len(history));self.assertEqual('OWN',history[0]['relationship']);self.assertNotIn('payload_digest',history[0])

    def test_23_stale_name_and_concurrent_membership_edits(self):
        from fastapi.testclient import TestClient
        aid=self.group_rows['group seed']['account_id']
        def current():return next(a for a in self.client.get('/api/v1/finance/account-management').json()['accounts'] if a['id']==aid)
        a=current();route='/api/v1/finance/accounts/'+aid+'/management'
        payload={'name':'New management name','group_id':self.group_ids[1],'relationship':'JOINT',
                 'previous':a['group_event_id'],'previous_name':a['name_event_id'],'key':str(uuid.uuid4())}
        self.assertEqual(200,self.client.post('/api/v1/finance/accounts/'+aid+'/name',json={'name':'Concurrent rename','previous':a['name_event_id'],'key':str(uuid.uuid4())}).status_code)
        self.assertEqual(409,self.client.post(route,json=payload).status_code)
        self.assertEqual(self.group_ids[0],current()['group_id']);self.assertEqual('Concurrent rename',current()['display_name'])
        a=current();payload.update(group_id=self.group_ids[0],relationship='OWN',previous_name=a['name_event_id'])
        def submit(i):
            c=TestClient(self.client.app);c.cookies.update(self.client.cookies)
            return c.post(route,json={**payload,'name':'Concurrent '+str(i),'key':str(uuid.uuid4())},headers={'Origin':'http://testserver'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(submit,[1,2]))
        self.assertEqual([200,409],sorted(results));self.assertEqual(self.group_ids[0],current()['group_id'])

    def test_24_transfer_boundary_rechecked_without_rewriting_history(self):
        rows=self.group_rows;seed=rows['group seed'];target=rows['group candidate'];savings=rows['group savings']
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+seed['id']+'/classification',json={
            'transaction_type':'TRANSFER','category':'overboekingen','subcategory':'overboekingen_eigen_rekening','merchant':'',
            'previous':None,'key':str(uuid.uuid4())}).status_code)
        route='/api/v1/finance/transactions/'+seed['id']+'/suggestions'
        proposal=self.client.get(route).json();self.assertEqual([target['id']],[r['id'] for r in proposal['transactions']])
        payload={'seed_transaction_id':seed['id'],'seed_review_id':proposal['seed_review_id'],
                 'items':[{'id':target['id'],'previous':None}],'key':str(uuid.uuid4())}
        def move(gid,relation):
            a=next(a for a in self.client.get('/api/v1/finance/account-management').json()['accounts'] if a['id']==savings['account_id'])
            return self.client.post('/api/v1/finance/accounts/'+a['id']+'/management',json={'name':a['display_name'] or '',
                'group_id':gid,'relationship':relation,'previous':a['group_event_id'],'previous_name':a['name_event_id'],'key':str(uuid.uuid4())})
        self.assertEqual(200,move(self.group_ids[1],'JOINT').status_code)
        self.assertEqual('transfer_group_required',self.client.get(route).json()['reason'])
        self.assertEqual(409,self.client.post('/api/v1/finance/suggestions/approve',json=payload).status_code)
        current=next(r for r in self.client.get('/api/v1/finance/data?year=2016').json()['transactions'] if r['id']==seed['id'])
        self.assertEqual(proposal['seed_review_id'],current['review_id']);self.assertEqual('TRANSFER',current['transaction_type'])
        self.assertEqual(200,move(None,'UNASSIGNED').status_code)
        self.assertEqual(0,self.client.get(route).json()['total'])
        self.assertEqual(200,move(self.group_ids[0],'OWN').status_code)
        self.assertEqual(200,self.client.post('/api/v1/finance/suggestions/approve',json=payload).status_code)
        totals=self.client.get('/api/v1/finance/data',params={'group':self.group_ids[0],'year':'2016','category':'overboekingen','transaction_type':'TRANSFER'}).json()['totals']
        self.assertEqual('2',totals['total']);self.assertEqual('20.00',totals['transfer_out']);self.assertEqual('0',totals['expenses'])

    def test_25_membership_constraints_append_only_and_rollback(self):
        from core.finance.store import connection
        import psycopg2
        a,b=self.group_rows['group seed']['account_id'],self.group_rows['group savings']['account_id']
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_account_group_events WHERE account_id=%s ORDER BY sequence_no DESC LIMIT 1',(a,));wrong_previous=cur.fetchone()[0]
        with self.assertRaises(psycopg2.Error):
            with connection() as conn,conn.cursor() as cur:
                cur.execute("""INSERT INTO finance.finance_account_group_events(account_id,relationship,supersedes_event_id,actor,idempotency_key,payload_digest)
                    VALUES (%s,'UNASSIGNED',%s,'test',%s,'test')""",(b,wrong_previous,str(uuid.uuid4())))
        for table in ('finance_wealth_groups','finance_wealth_group_events','finance_account_group_events'):
            for sql in ('DELETE FROM finance.'+table,'TRUNCATE finance.'+table):
                with self.assertRaises(psycopg2.Error):
                    with self.admin.cursor() as cur:cur.execute(sql)
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260923_add_finance_wealth_groups.sql').read_text(encoding='utf-8'))
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        self.assertEqual(200,self.client.get('/api/v1/finance/account-management').status_code)


    def test_26_bank_balances_backfill_replay_scope_and_rollback(self):
        from tests.test_finance_balances import with_balances
        from core.finance.balances import backfill_one
        from core.finance.store import connection
        import psycopg2
        source=with_balances(sample(message='balance-legacy',description='BALANCE SYNTHETIC',amount='12.34'))
        # Simulate an import made before balance extraction existed.
        with patch('core.finance.balances.persist'):
            self.import_file(source,'balance-legacy.xml')
        with self.admin.cursor() as cur:
            cur.execute("SELECT id FROM finance.finance_accounts WHERE identity_key=%s",(__import__('core.finance.crypto',fromlist=['fingerprint']).fingerprint('account-v1',IBAN),))
            aid=str(cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_transactions');before=cur.fetchone()[0]
        self.assertEqual(1,self.client.get('/api/v1/finance/data').json()['bank_balances']['pending'])
        with connection(worker=True) as conn:self.assertTrue(backfill_one(conn))
        with connection(worker=True) as conn:self.assertFalse(backfill_one(conn))
        data=self.client.get('/api/v1/finance/data',params={'account':aid}).json()['bank_balances']
        self.assertEqual('7.66',data['total']);self.assertEqual('2026-09-01',data['as_of'])
        self.assertEqual('20.00',data['accounts'][0]['opening'])
        self.assertEqual(data,self.client.get('/api/v1/finance/data',params={'account':aid,'category':'uncategorized','transaction_type':'INCOME'}).json()['bank_balances'])
        historic=self.client.get('/api/v1/finance/data',params={'account':aid,'date_from':'2026-01-01','date_to':'2026-08-30'}).json()['bank_balances']
        self.assertIsNone(historic['total'])
        self.assertTrue(self.import_file(source,'balance-copy.xml')['replay'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions');self.assertEqual(before,cur.fetchone()[0])
            cur.execute('SELECT private_data,batch_id FROM finance.finance_bank_balances')
            rows=cur.fetchall();self.assertEqual(1,len(rows));self.assertNotIn('7.66',rows[0][0]);batch=str(rows[0][1])
        for table in ('finance_bank_balances','finance_balance_extractions'):
            for verb in ('DELETE FROM','TRUNCATE'):
                with self.assertRaises(psycopg2.Error):
                    with self.admin.cursor() as cur:cur.execute(verb+' finance.'+table)
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260923_add_finance_bank_balances.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+batch+'/rollback',json={'confirm':True}).status_code)
        self.assertIsNone(self.client.get('/api/v1/finance/data',params={'account':aid}).json()['bank_balances']['total'])

    def test_27_balance_snapshot_conflicts_and_refresh_authorization(self):
        from tests.test_finance_balances import with_balances
        from core.finance.crypto import fingerprint
        from core.finance.store import connection
        from fastapi.testclient import TestClient
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',IBAN),));aid=str(cur.fetchone()[0])
        self.import_file(with_balances(sample(message='bank-a',description='BANK A')))
        self.import_file(with_balances(sample(message='bank-b',description='BANK B'),opening='30.00',closing='17.66'))
        data=self.client.get('/api/v1/finance/data',params={'account':aid}).json()['bank_balances']
        self.assertIsNone(data['total']);self.assertEqual('conflict',data['accounts'][0]['status'])
        outsider=TestClient(self.client.app);outsider.headers['origin']='http://testserver'
        self.assertEqual(401,outsider.post('/api/v1/finance/balances/refresh',json={}).status_code)
        self.assertEqual(403,self.client.post('/api/v1/finance/balances/refresh',json={},headers={'origin':'http://other'}).status_code)
        response=self.client.post('/api/v1/finance/balances/refresh',json={});self.assertEqual(200,response.status_code)
        self.assertEqual(response.json(),self.client.post('/api/v1/finance/balances/refresh',json={}).json())


    def test_28_asn_number_is_primary_duplicate_key(self):
        from tests.test_finance_bank_references import numbered,account
        from core.finance.crypto import fingerprint
        source=numbered(description='NUMBERED SYNTHETIC')
        first=self.import_file(source)
        self.assertEqual('imported',first['status'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda i:self.import_file(numbered(message='download-'+str(i),description='NUMBERED SYNTHETIC')),range(2)))
        self.assertTrue(all(r['unresolved']==0 for r in results))
        self.assertTrue(self.import_file(source)['replay'])
        # Same amount/date/text, DIFFERENT bank number really is a second payment.
        self.assertEqual(0,self.import_file(numbered(ref='SYNTHETIC-002',description='NUMBERED SYNTHETIC'))['unresolved'])
        # Same number on another account must not collapse across accounts.
        self.assertEqual(0,self.import_file(numbered(n=2,description='NUMBERED SYNTHETIC'))['unresolved'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account()),));aid=str(cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_transactions WHERE account_id=%s',(aid,));self.assertEqual(2,cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM finance.finance_duplicate_events WHERE actor='asn-ntryref-v1' AND decision='same'");self.assertEqual(2,cur.fetchone()[0])
            cur.execute('SELECT private_data FROM finance.finance_record_bank_references');self.assertTrue(all('SYNTHETIC' not in r[0] for r in cur.fetchall()))
        data=self.client.get('/api/v1/finance/data',params={'account':aid}).json()
        self.assertEqual('2',data['totals']['total'])

    def test_29_conflicting_ids_stay_visible_with_original_payment(self):
        from tests.test_finance_bank_references import numbered
        result=self.import_file(numbered(message='conflicting-download',description='NUMBERED SYNTHETIC',amount='99.99'))
        self.assertEqual(1,result['unresolved'])
        pending=self.client.get('/api/v1/finance/unresolved');self.assertEqual(200,pending.status_code)
        row=next(r for r in pending.json()['records'] if r.get('entry_reference')=='SYNTHETIC-001')
        self.assertEqual('NUMBERED SYNTHETIC',row['candidates'][0]['description'])
        self.assertEqual('-12.34',row['candidates'][0]['amount'])
        self.assertEqual('SYNTHETIC-001',row['candidates'][0]['entry_reference'])
        self.assertFalse(row['candidates'][0]['can_link'])
        self.assertNotIn('private_data',row['candidates'][0])
        self.assertNotIn('identity_key',row['candidates'][0])
        result=self.import_file(numbered(message='conflict-again',description='NUMBERED SYNTHETIC'))
        self.assertEqual(1,result['unresolved']) # Historical conflict is not silently ignored.

    def test_30_historical_reconciliation_without_reimport_and_resource_gate(self):
        from dataclasses import asdict
        from unittest.mock import MagicMock
        from tests.test_finance_bank_references import numbered,account
        from core.finance.store import connection
        from core.finance.crypto import fingerprint
        import finance_worker
        # Simulate the previous importer: no indexed references or reference in payload.
        with patch('core.finance.bank_references.usable',return_value=False),patch('core.finance.bank_references.mark_extracted'),patch('core.finance.store.asdict',side_effect=lambda e:{k:v for k,v in asdict(e).items() if k!='entry_reference'}):
            self.import_file(numbered(ref='OLD-001',n=3,description='HISTORICAL SYNTHETIC'))
            overlap=self.import_file(numbered(ref='OLD-001',n=3,description='HISTORICAL SYNTHETIC',message='overlap'))
            distinct=self.import_file(numbered(ref='OLD-002',n=3,description='HISTORICAL SYNTHETIC',message='second-real-payment'))
        self.assertEqual(1,overlap['unresolved']);self.assertEqual(1,distinct['unresolved'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(3)),));aid=str(cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_import_batches');batches=cur.fetchone()[0]
            cur.execute('SELECT count(*) FROM finance.finance_source_documents');sources=cur.fetchone()[0]
            # Finish the unrelated synthetic balance request from test 27.
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        response=self.client.post('/api/v1/finance/duplicates/reconcile',json={});self.assertEqual(200,response.status_code)
        jid=response.json()['job_id']
        self.assertEqual(jid,self.client.post('/api/v1/finance/duplicates/reconcile',json={}).json()['job_id'])
        with patch('finance_worker.gate',return_value='controlled_execution_priority'),patch('finance_worker.source_root',side_effect=AssertionError('No filesystem import allowed')):
            finance_worker.scan(MagicMock())
        with self.admin.cursor() as cur:
            cur.execute('SELECT status,waiting_reason FROM finance.finance_ingest_jobs WHERE id=%s',(jid,));self.assertEqual(('pending','controlled_execution_priority'),cur.fetchone())
            cur.execute('SELECT count(*) FROM finance.finance_transactions WHERE account_id=%s',(aid,));self.assertEqual(1,cur.fetchone()[0])
        with patch('finance_worker.gate',return_value=None),patch('finance_worker.source_root',side_effect=AssertionError('No filesystem import allowed')):
            finance_worker.scan(MagicMock())
        with self.admin.cursor() as cur:
            cur.execute('SELECT status,error_code FROM finance.finance_ingest_jobs WHERE id=%s',(jid,));self.assertEqual(('done',None),cur.fetchone())
            cur.execute('SELECT count(*) FROM finance.finance_transactions WHERE account_id=%s',(aid,));self.assertEqual(2,cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_import_batches');self.assertEqual(batches,cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_source_documents');self.assertEqual(sources,cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM finance.finance_import_records r WHERE r.account_id=%s AND r.initial_outcome='unresolved' AND NOT EXISTS(SELECT 1 FROM finance.finance_duplicate_events d WHERE d.record_id=r.id)",(aid,));self.assertEqual(0,cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_duplicate_events');decisions=cur.fetchone()[0]
        # Re-run remains idempotent, including still unresolved conflicts elsewhere.
        self.client.post('/api/v1/finance/duplicates/reconcile',json={})
        with patch('finance_worker.gate',return_value=None),patch('finance_worker.source_root',side_effect=AssertionError('No filesystem import allowed')):
            finance_worker.scan(MagicMock())
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_duplicate_events');self.assertEqual(decisions,cur.fetchone()[0])

    def test_31_reference_evidence_auth_constraints_and_rollback(self):
        import psycopg2
        from fastapi.testclient import TestClient
        from core.finance.store import connection
        outsider=TestClient(self.client.app);outsider.headers['origin']='http://testserver'
        self.assertEqual(401,outsider.post('/api/v1/finance/duplicates/reconcile',json={}).status_code)
        self.assertEqual(403,self.client.post('/api/v1/finance/duplicates/reconcile',json={},headers={'origin':'http://other'}).status_code)
        for table in ('finance_record_bank_references','finance_reference_extractions'):
            for sql in ('DELETE FROM finance.'+table,'TRUNCATE finance.'+table):
                with self.assertRaises(psycopg2.Error):
                    with self.admin.cursor() as cur:cur.execute(sql)
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260924_add_finance_bank_references.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        self.assertEqual(200,self.client.get('/api/v1/finance/data').status_code)


    def test_32_manual_distinct_decisions_are_never_rewritten(self):
        from tests.test_finance_bank_references import numbered,account
        from core.finance.crypto import fingerprint
        from core.finance.store import connection
        from core.finance.bank_references import backfill_one,reconcile_chunk
        with patch('core.finance.bank_references.usable',return_value=False),patch('core.finance.bank_references.mark_extracted'):
            self.import_file(numbered(ref='MANUAL-001',n=4,description='MANUAL SYNTHETIC'))
            self.import_file(numbered(ref='MANUAL-001',n=4,description='MANUAL SYNTHETIC',message='second'))
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(4)),));aid=str(cur.fetchone()[0])
            cur.execute("SELECT id FROM finance.finance_import_records WHERE account_id=%s AND initial_outcome='unresolved'",(aid,));rid=str(cur.fetchone()[0])
        response=self.client.post('/api/v1/finance/unresolved/'+rid,json={'key':str(uuid.uuid4()),'decision':'distinct'})
        self.assertEqual(200,response.status_code)
        while True:
            with connection(worker=True) as conn:more=backfill_one(conn)
            if not more:break
        incoming=self.import_file(numbered(ref='MANUAL-001',n=4,description='MANUAL SYNTHETIC',message='third'))
        self.assertEqual(1,incoming['unresolved'])
        after=None
        while True:
            with connection(worker=True) as conn:after=reconcile_chunk(conn,after,limit=1)
            if after is None:break
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions WHERE account_id=%s',(aid,));self.assertEqual(2,cur.fetchone()[0])
            cur.execute('SELECT actor,decision FROM finance.finance_duplicate_events WHERE record_id=%s',(rid,));self.assertEqual(('owner','distinct'),cur.fetchone())

    def test_33_rolled_back_evidence_can_link_again_without_duplicate_booking(self):
        from tests.test_finance_bank_references import numbered,account
        from core.finance.crypto import fingerprint
        self.import_file(numbered(ref='ROLLBACK-001',n=5,description='ROLLBACK SYNTHETIC'))
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(5)),));aid=str(cur.fetchone()[0])
            cur.execute('SELECT batch_id FROM finance.finance_import_records WHERE account_id=%s',(aid,));batch=str(cur.fetchone()[0])
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+batch+'/rollback',json={'confirm':True}).status_code)
        self.assertEqual('0',self.client.get('/api/v1/finance/data',params={'account':aid}).json()['totals']['total'])
        self.assertEqual(0,self.import_file(numbered(ref='ROLLBACK-001',n=5,description='ROLLBACK SYNTHETIC',message='another-source'))['unresolved'])
        self.assertEqual('1',self.client.get('/api/v1/finance/data',params={'account':aid}).json()['totals']['total'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions WHERE account_id=%s',(aid,));self.assertEqual(1,cur.fetchone()[0])


    def test_92_recurring_detection_persistence_worker_and_provenance(self):
        from core.finance.crypto import fingerprint
        from core.finance.store import connection
        from core.finance.recurring import step
        from tests.test_finance_bank_references import numbered,account
        from unittest.mock import Mock
        import finance_worker
        import psycopg2
        originals=[]
        for n in (88701,88702):
            for stamp,amount in [('2026-06-18','117'),('2026-07-18','124'),('2026-08-19','119'),('2026-09-18','131')]:
                source=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=n,amount=amount)
                source=source.replace(b'2026-09-01',stamp.encode()).replace(b'Synthetische winkel',b'Synthetic recurring merchant')
                source=source.replace(b'</RltdPties>',('<CdtrAcct><Id><IBAN>'+account(88702)+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
                self.import_file(source)
                if n==88701:originals.append(source)
        with self.admin.cursor() as cur:
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(88701)),))
            aid=str(cur.fetchone()[0])
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(88702)),))
            other=str(cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_transactions');transaction_count=cur.fetchone()[0]
            cur.execute('SELECT count(*) FROM finance.finance_review_events');review_count=cur.fetchone()[0]
        group=self.client.post('/api/v1/finance/wealth-groups',json={'name':'Synthetic recurring scope','key':str(uuid.uuid4())}).json()['group_id']
        for account_id in (aid,other):
            response=self.client.post('/api/v1/finance/accounts/'+account_id+'/management',json={
                'group_id':group,'relationship':'OWN','name':'Synthetic account','key':str(uuid.uuid4())})
            self.assertEqual(200,response.status_code,response.text)
        self.assertEqual(422,self.client.get('/api/v1/finance/recurring?account=invalid').status_code)
        self.assertEqual(422,self.client.get('/api/v1/finance/recurring?page=-1').status_code)
        with patch.dict(os.environ,{'CORE_FINANCE_ENABLED':'false'}):
            self.assertEqual(503,self.client.post('/api/v1/finance/recurring/detect',json={}).status_code)
        from fastapi.testclient import TestClient
        locked=TestClient(self.client.app)
        self.assertEqual(401,locked.get('/api/v1/finance/recurring').status_code)
        job=self.client.post('/api/v1/finance/recurring/detect',json={}).json()['job_id']
        self.assertEqual(job,self.client.post('/api/v1/finance/recurring/detect',json={}).json()['job_id'])
        with patch('finance_worker.gate',return_value='waiting_for_cpu'),patch('core.finance.recurring.step') as detect_step:
            finance_worker.scan(Mock())
            detect_step.assert_not_called()
        with patch('finance_worker.gate',return_value=None),patch('core.finance.local_classification.generate',side_effect=AssertionError('LLM forbidden')):
            finance_worker.scan(Mock())
        def listing(account_id=aid):
            response=self.client.get('/api/v1/finance/recurring',params={'account':account_id})
            self.assertEqual(200,response.status_code,response.text)
            return response.json()['patterns']
        result=listing()
        self.assertEqual(1,len(result));pattern=result[0]
        self.assertEqual('monthly',pattern['cadence'])
        self.assertEqual('periodic_transfer',pattern['recurring_type'])
        self.assertEqual('other_recurring',listing(other)[0]['recurring_type'])
        self.assertEqual('proposed',pattern['status']);self.assertFalse(pattern['stale'])
        self.assertEqual('-121.50',pattern['typical_amount']);self.assertEqual('2026-10-18',pattern['next_expected'])
        members=self.client.get('/api/v1/finance/recurring/'+pattern['id']+'/transactions').json()
        self.assertEqual(4,len(members['transactions']))
        self.assertTrue(all(t['category_code'] is None for t in members['transactions']))
        self.assertEqual(404,self.client.get('/api/v1/finance/recurring/'+str(uuid.uuid4())+'/transactions').status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT status FROM finance.finance_ingest_jobs WHERE id=%s',(job,));self.assertEqual('done',cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_transactions');self.assertEqual(transaction_count,cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_review_events');self.assertEqual(review_count,cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_recurring_detections');count=cur.fetchone()[0]
            cur.execute('SELECT private_data FROM finance.finance_recurring_detections');self.assertTrue(all('Synthetic' not in r[0] for r in cur.fetchall()))
        # Replay completed job and a new job on unchanged input do not duplicate evidence.
        with connection(worker=True) as conn:self.assertFalse(step(conn,job))
        self.client.post('/api/v1/finance/recurring/detect',json={})
        with patch('finance_worker.gate',return_value=None):finance_worker.scan(Mock())
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_recurring_detections');self.assertEqual(count,cur.fetchone()[0])
        for table in ('finance_recurring_patterns','finance_recurring_detections','finance_recurring_members','finance_recurring_scans'):
            for verb in ('DELETE FROM','TRUNCATE'):
                with self.assertRaises(psycopg2.Error):
                    with self.admin.cursor() as cur:cur.execute(verb+' finance.'+table)
        # A committed snapshot cannot acquire new members afterwards.
        with self.assertRaises(psycopg2.Error):
            with connection(worker=True) as conn,conn.cursor() as cur:
                cur.execute('INSERT INTO finance.finance_recurring_members VALUES (%s,%s)',(pattern['detection_id'],self.client.get('/api/v1/finance/recurring/'+listing(other)[0]['id']+'/transactions').json()['transactions'][0]['id']))
        # Rollback hides stale evidence immediately, then a refresh appends inactive evidence.
        for member in members['transactions'][:3]:
            with self.admin.cursor() as cur:
                cur.execute('SELECT r.batch_id FROM finance.finance_transactions t JOIN finance.finance_import_records r ON r.id=t.record_id WHERE t.id=%s',(member['id'],))
                bid=str(cur.fetchone()[0])
            self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+bid+'/rollback',json={'confirm':True}).status_code)
        self.assertEqual([],listing())
        self.client.post('/api/v1/finance/recurring/detect',json={})
        with patch('finance_worker.gate',return_value=None):finance_worker.scan(Mock())
        self.assertEqual('inactive',listing()[0]['status'])
        # Restored source links may reintroduce identical older evidence: append a
        # fresh active snapshot rather than remaining stuck on the inactive one.
        for source in originals:self.import_file(source.replace(b'</MsgId>',b'-restored</MsgId>'))
        self.client.post('/api/v1/finance/recurring/detect',json={})
        with patch('finance_worker.gate',return_value=None):finance_worker.scan(Mock())
        restored=listing()[0]
        self.assertEqual('proposed',restored['status'])
        self.assertEqual(pattern['id'],restored['id'])
        self.assertNotEqual(pattern['detection_id'],restored['detection_id'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions');self.assertEqual(transaction_count,cur.fetchone()[0])
        self.client.post('/api/v1/finance/import',json={})
        self.assertEqual(409,self.client.post('/api/v1/finance/recurring/detect',json={}).status_code)

        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260930_add_finance_recurring.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        self.assertEqual(200,self.client.get('/api/v1/finance/recurring').status_code)

    def test_93_recurring_owner_review_replay_conflict_and_audit(self):
        import psycopg2
        from core.finance.store import connection
        listing=lambda:self.client.get('/api/v1/finance/recurring').json()['patterns']
        pattern=next(p for p in listing() if p['active'])
        url='/api/v1/finance/recurring/'+pattern['id']+'/review'
        payload=dict(key=str(uuid.uuid4()),previous=None,detection_id=pattern['detection_id'],status='confirmed',recurring_type='subscription')
        self.assertEqual(422,self.client.post(url,json={**payload,'status':'nonsense'}).status_code)
        self.assertEqual(200,self.client.post(url,json=payload).status_code)
        self.assertEqual(200,self.client.post(url,json=payload).status_code)
        self.assertEqual(409,self.client.post(url,json={**payload,'status':'rejected'}).status_code)
        self.assertEqual(409,self.client.post(url,json={**payload,'key':str(uuid.uuid4())}).status_code)
        current=next(p for p in listing() if p['id']==pattern['id'])
        self.assertEqual('confirmed',current['status']);self.assertEqual('subscription',current['reviewed_type'])
        self.assertEqual(current['observation_count'],sum(c['count'] for c in current['classifications']))
        payload.update(previous=current['review_id'],key=str(uuid.uuid4()),status='rejected')
        self.assertEqual(200,self.client.post(url,json=payload).status_code)
        self.assertEqual('rejected',next(p for p in listing() if p['id']==pattern['id'])['status'])
        self.assertEqual(409,self.client.post(url,json={**payload,'key':str(uuid.uuid4()),'detection_id':str(uuid.uuid4())}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_recurring_reviews WHERE pattern_id=%s',(pattern['id'],))
            self.assertEqual(2,cur.fetchone()[0])
        for sql in ('UPDATE finance.finance_recurring_reviews SET status=\'proposed\'', 'DELETE FROM finance.finance_recurring_reviews', 'TRUNCATE finance.finance_recurring_reviews'):
            with self.assertRaises(psycopg2.Error):
                with self.admin.cursor() as cur:cur.execute(sql)
            with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20260930_add_finance_recurring_reviews.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        with connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT count(*) AS n FROM finance.finance_recurring_reviews')
            self.assertGreaterEqual(cur.fetchone()['n'],2)
        # New evidence must not reset the owner's rejection.
        with connection(worker=True) as conn,conn.cursor() as cur:
            cur.execute("INSERT INTO finance.finance_ingest_jobs(job_kind,status) VALUES ('recurring','done') RETURNING id")
            job=cur.fetchone()['id']
            cur.execute("""INSERT INTO finance.finance_recurring_detections
                (pattern_id,job_id,evidence_key,active,cadence,confidence,observation_count,private_data,detection_version)
                SELECT pattern_id,%s,evidence_key,active,cadence,confidence,observation_count,private_data,detection_version
                FROM finance.finance_recurring_detections WHERE id=%s RETURNING id""",(job,pattern['detection_id']))
            new_detection=cur.fetchone()['id']
            cur.execute("INSERT INTO finance.finance_recurring_members SELECT %s,transaction_id FROM finance.finance_recurring_members WHERE detection_id=%s",(new_detection,pattern['detection_id']))
        updated=next(p for p in listing() if p['id']==pattern['id'])
        self.assertEqual('rejected',updated['status']);self.assertTrue(updated['new_evidence'])
        reopened={**payload,'key':str(uuid.uuid4()),'previous':updated['review_id'],'detection_id':updated['detection_id'],'status':'proposed'}
        self.assertEqual(200,self.client.post(url,json=reopened).status_code)
        self.assertEqual('proposed',next(p for p in listing() if p['id']==pattern['id'])['status'])
        # Owner-only middleware also covers review writes.
        from fastapi.testclient import TestClient
        with TestClient(self.client.app) as anonymous:
            self.assertEqual(401,anonymous.post(url,json=payload,headers={'origin':'http://testserver'}).status_code)

    def test_94_recurring_merge_selected_classification_and_unlink(self):
        from core.finance.store import connection,enqueue
        from core.finance.recurring import step
        from core.finance.crypto import fingerprint
        from tests.test_finance_bank_references import numbered,account
        import psycopg2
        for merchant,year,amount in [('Synthetic subscription original',2023,'17.99'),('Synthetic subscription renamed',2026,'21.99')]:
            for month in (7,8,9):
                source=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=88123,amount=amount)
                source=source.replace(b'2026-09-01',f'{year}-{month:02d}-28'.encode()).replace(b'Synthetische winkel',merchant.encode())
                source=source.replace(b'</RltdPties>',('<CdtrAcct><Id><IBAN>'+account(88124)+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
                self.import_file(source)
        with self.admin.cursor() as cur:
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(88123)),));aid=str(cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_transactions');before=cur.fetchone()[0]
        with connection(worker=True) as conn,conn.cursor() as cur:job=enqueue(cur,'recurring')
        while True:
            with connection(worker=True) as conn:
                if not step(conn,job):break
        listing=lambda:self.client.get('/api/v1/finance/recurring',params={'account':aid}).json()['patterns']
        parts=sorted(listing(),key=lambda p:p['last_observed'])
        self.assertEqual(2,len(parts));source,target=parts
        link_url='/api/v1/finance/recurring/'+source['id']+'/link'
        body={'key':str(uuid.uuid4()),'parent_id':target['id'],'previous':None}
        other=next(p for p in self.client.get('/api/v1/finance/recurring').json()['patterns'] if p['account_id']!=aid)
        self.assertEqual(422,self.client.post(link_url,json={**body,'parent_id':other['id']}).status_code)
        for _ in range(2):self.assertEqual(200,self.client.post(link_url,json=body).status_code)
        merged=listing();self.assertEqual(1,len(merged));self.assertEqual(2,len(merged[0]['components']))
        self.assertEqual(6,merged[0]['observation_count']);self.assertEqual('22.23',merged[0]['price_change_percent']);self.assertIsNone(merged[0]['next_expected'])
        self.assertEqual(422,self.client.post('/api/v1/finance/recurring/'+target['id']+'/link',json={**body,'key':str(uuid.uuid4()),'parent_id':source['id']}).status_code)
        transactions=self.client.get('/api/v1/finance/recurring/'+target['id']+'/transactions').json()['transactions'];self.assertEqual(6,len(transactions))
        with self.admin.cursor() as cur:
            cur.execute("SELECT code,transaction_type FROM finance.finance_categories WHERE code='abonnementen'");category,kind=cur.fetchone()
        classify_url='/api/v1/finance/recurring/'+target['id']+'/classify'
        payload={'key':str(uuid.uuid4()),'items':[{'id':t['id'],'previous':t['review_id']} for t in transactions[:2]],'category':category,'subcategory':'abonnementen_telefoon','transaction_type':kind}
        response=self.client.post(classify_url,json=payload);self.assertEqual(200,response.status_code,response.text)
        self.assertEqual(200,self.client.post(classify_url,json=payload).status_code)
        self.assertEqual(409,self.client.post(classify_url,json={**payload,'category':'changed'}).status_code)
        updated=self.client.get('/api/v1/finance/recurring/'+target['id']+'/transactions').json()['transactions']
        self.assertEqual(2,sum(t['confirmed'] for t in updated))
        self.assertTrue(all(t['category_code'] is None for t in updated[2:]))
        current=updated[0];overwrite={**payload,'key':str(uuid.uuid4()),'items':[{'id':current['id'],'previous':current['review_id']}]}
        self.assertEqual(409,self.client.post(classify_url,json=overwrite).status_code)
        self.assertEqual(200,self.client.post(classify_url,json={**overwrite,'overwrite':True}).status_code)
        # An unrelated ID atomically rejects the whole request.
        invalid={**payload,'key':str(uuid.uuid4()),'items':[{'id':updated[2]['id'],'previous':None},{'id':str(uuid.uuid4()),'previous':None}]}
        self.assertEqual(409,self.client.post(classify_url,json=invalid).status_code)
        component=next(c for c in merged[0]['components'] if c['id']==source['id'])
        self.assertEqual(409,self.client.post(link_url,json={**body,'key':str(uuid.uuid4()),'parent_id':None}).status_code)
        self.assertEqual(200,self.client.post(link_url,json={'key':str(uuid.uuid4()),'parent_id':None,'previous':component['link_id']}).status_code)
        self.assertEqual(2,len(listing()))
        advice=next(p for p in listing() if p['id']==target['id'])
        self.assertEqual('subscription',advice['proposed_type']);self.assertEqual('proposed',advice['status'])
        untouched=next(p for p in listing() if p['id']==source['id'])
        review={'key':str(uuid.uuid4()),'previous':untouched['review_id'],'detection_id':untouched['detection_id'],'status':'confirmed','recurring_type':'fixed_cost'}
        self.assertEqual(200,self.client.post('/api/v1/finance/recurring/'+source['id']+'/review',json=review).status_code)
        after=self.client.get('/api/v1/finance/recurring/'+source['id']+'/transactions').json()['transactions']
        self.assertTrue(all(not t['confirmed'] for t in after))
        self.assertEqual('fixed_cost',next(p for p in listing() if p['id']==source['id'])['reviewed_type'])

        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions');self.assertEqual(before,cur.fetchone()[0])
        for sql in ('DELETE FROM finance.finance_recurring_links','TRUNCATE finance.finance_recurring_links',Path('database/migrations/rollback/20261001_add_finance_recurring_links.sql').read_text()):
            with self.assertRaises(psycopg2.Error):
                with self.admin.cursor() as cur:cur.execute(sql)
            with self.admin.cursor() as cur:cur.execute('ROLLBACK')

    def test_95_joint_approval_preview_all_scope_snapshot_and_rollback(self):
        from core.finance.store import connection,enqueue
        from core.finance.recurring import step,month_date
        from core.finance.crypto import fingerprint
        from tests.test_finance_bank_references import numbered,account
        from dashboard.finance import insert_manual_batch
        data=numbered(n=88234,ref='JOINT-BASE',message=str(uuid.uuid4()),amount='17.99')
        data=data.replace(b'Synthetische winkel',b'Synthetic subscription joint').replace(b'</RltdPties>',('<CdtrAcct><Id><IBAN>'+account(88235)+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
        start=data.index(b'<Ntry>');end=data.index(b'</Ntry>')+len(b'</Ntry>');entry=data[start:end]
        entries=[entry.replace(b'JOINT-BASE',('JOINT-'+str(i)).encode()).replace(b'2026-09-01',month_date(2020*12+i,18).isoformat().encode()) for i in range(65)]
        self.import_file(data[:start]+b''.join(entries)+data[end:])
        with self.admin.cursor() as cur:
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(fingerprint('account-v1',account(88234)),));aid=str(cur.fetchone()[0])
        with connection(worker=True) as conn,conn.cursor() as cur:job=enqueue(cur,'recurring')
        while True:
            with connection(worker=True) as conn:
                if not step(conn,job):break
        listing=lambda status:self.client.get('/api/v1/finance/recurring',params={'account':aid,'status':status}).json()['patterns']
        pattern=listing('proposed')[0];pid=pattern['id'];url='/api/v1/finance/recurring/'+pid+'/approve'
        get_preview=lambda:self.client.get('/api/v1/finance/recurring/'+pid+'/transactions?preview=true').json()
        preview=get_preview();self.assertEqual(65,preview['total']);self.assertEqual(50,len(preview['transactions']));self.assertFalse(preview['has_more'])
        self.assertEqual('2020-01-18',preview['date_from']);self.assertEqual('2025-05-18',preview['date_to'])
        self.assertEqual(preview['date_from'],preview['transactions'][0]['booking_date']);self.assertEqual(preview['date_to'],preview['transactions'][-1]['booking_date'])
        pages=[self.client.get('/api/v1/finance/recurring/'+pid+'/transactions?page='+str(i)).json()['transactions'] for i in (0,1)]
        outside=next(t for t in pages[0]+pages[1] if t['id'] not in {r['id'] for r in preview['transactions']})
        self.client.post('/api/v1/finance/transactions/'+outside['id']+'/classification',json={'key':str(uuid.uuid4()),'previous':outside['review_id'],'category':'boodschappen','subcategory':'boodschappen_supermarkt','transaction_type':'EXPENSE'})
        body={'key':str(uuid.uuid4()),'detection_id':pattern['detection_id'],'previous':pattern['review_id'],'recurring_type':'subscription','snapshot':preview['snapshot'],
            'classification':{'scope':'selected','items':[{'id':t['id'],'previous':t['review_id']} for t in preview['transactions'][:2]],'category':'abonnementen','subcategory':'abonnementen_streaming','transaction_type':'EXPENSE'}}
        self.assertEqual(409,self.client.post(url,json=body).status_code)
        body['snapshot']=get_preview()['snapshot']
        self.assertEqual(422,self.client.post(url,json={**body,'classification':{**body['classification'],'items':[]}}).status_code)
        selected=self.client.post(url,json=body);self.assertEqual(200,selected.status_code,selected.text);self.assertEqual(2,selected.json()['count'])
        self.assertEqual([],listing('proposed'));self.assertEqual(1,len(listing('confirmed')))
        fresh=get_preview();self.assertEqual(3,fresh['protected_count'])
        next_pattern=listing('all')[0]
        all_body={**body,'key':str(uuid.uuid4()),'snapshot':fresh['snapshot'],'previous':next_pattern['review_id'],
                  'classification':{k:v for k,v in body['classification'].items() if k!='items'}}
        all_body['classification']['scope']='all'
        def fail_after_classifications(cur,items):
            insert_manual_batch(cur,items)
            raise RuntimeError('synthetic failure')
        with patch('dashboard.finance.insert_manual_batch',side_effect=fail_after_classifications):
            self.assertEqual(503,self.client.post(url,json=all_body).status_code)
        self.assertEqual(fresh['snapshot'],get_preview()['snapshot'])
        result=self.client.post(url,json=all_body);self.assertEqual(200,result.status_code,result.text);self.assertEqual(62,result.json()['count'])
        self.assertEqual(200,self.client.post(url,json=all_body).status_code)
        self.assertEqual(409,self.client.post(url,json={**all_body,'recurring_type':'fixed_cost'}).status_code)
        current=get_preview();self.assertEqual(65,current['protected_count']);self.assertEqual(65,current['total'])
        outside_after=self.client.get('/api/v1/finance/recurring/'+pid+'/transactions?page=1').json()['transactions']
        all_after=self.client.get('/api/v1/finance/recurring/'+pid+'/transactions').json()['transactions']+outside_after
        self.assertEqual('boodschappen',next(t for t in all_after if t['id']==outside['id'])['category_code'])
        self.assertEqual(64,sum(t['category_code']=='abonnementen' for t in all_after))
        self.assertEqual(pid,self.client.get('/api/v1/finance/recurring',params={'status':'all','focus':pid}).json()['patterns'][0]['id'])
        # Keeping categories confirms only the pattern; no transaction review is added.
        latest=listing('all')[0];snap=get_preview()['snapshot']
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_review_events');review_count=cur.fetchone()[0]
        keep={**body,'key':str(uuid.uuid4()),'snapshot':snap,'previous':latest['review_id'],'recurring_type':'fixed_cost','classification':None}
        self.assertEqual(200,self.client.post(url,json=keep).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_review_events');self.assertEqual(review_count,cur.fetchone()[0])
        # Explicit overwrite also covers previously protected rows, outside the preview.
        latest=listing('all')[0]
        overwrite={**all_body,'key':str(uuid.uuid4()),'snapshot':get_preview()['snapshot'],'previous':latest['review_id'],
                   'classification':{**all_body['classification'],'overwrite':True}}
        result=self.client.post(url,json=overwrite);self.assertEqual(200,result.status_code,result.text);self.assertEqual(65,result.json()['count'])
        self.assertEqual('abonnementen',get_preview()['classification']['category_code'])
        from fastapi.testclient import TestClient
        with TestClient(self.client.app) as anonymous:
            self.assertEqual(401,anonymous.post(url,json=overwrite,headers={'origin':'http://testserver'}).status_code)
        self.assertEqual(403,self.client.post(url,json=overwrite,headers={'origin':'http://other.example'}).status_code)

        # A fresh detection preserves the confirmed owner decision and filter state.
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        with connection(worker=True) as conn,conn.cursor() as cur:job=enqueue(cur,'recurring')
        while True:
            with connection(worker=True) as conn:
                if not step(conn,job):break
        self.assertEqual([],listing('proposed'));self.assertEqual('confirmed',listing('confirmed')[0]['status'])
        self.assertEqual(422,self.client.get('/api/v1/finance/recurring?status=invalid').status_code)



    def test_96_core_pass_commits_before_offline_llm_and_resumes(self):
        from core.finance.store import connection,enqueue
        from core.finance.local_classification import step,LocalLLMUnavailable
        from tests.test_finance_bank_references import numbered,account
        from unittest.mock import Mock
        import finance_worker
        import psycopg2
        party='Synthetic phase merchant '+uuid.uuid4().hex
        def create(known):
            data=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99301 if known else 99302)
            name=party if known else 'Synthetic unresolved '+uuid.uuid4().hex
            data=data.replace(b'Synthetische winkel',name.encode()).replace(b'</RltdPties>',
                ('<CdtrAcct><Id><IBAN>'+account(99303 if known else 99304)+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
            self.import_file(data)
            with self.admin.cursor() as cur:
                cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1')
                return str(cur.fetchone()[0])
        seed=create(True);matched=create(True);unmatched=create(False)
        response=self.client.post('/api/v1/finance/transactions/'+seed+'/classification',json={
            'key':str(uuid.uuid4()),'previous':None,'category':'boodschappen','transaction_type':'EXPENSE'})
        self.assertEqual(200,response.status_code,response.text)
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        with connection() as conn,conn.cursor() as cur:
            job=enqueue(cur,'categorize')
            for tid in (matched,unmatched):cur.execute('INSERT INTO finance.finance_categorization_targets VALUES (%s,%s)',(job,tid))
        offline=Mock(side_effect=LocalLLMUnavailable('finance_local_llm_unavailable'))
        with patch('core.finance.local_classification.BATCH_SIZE',1):
            with connection(worker=True) as conn:self.assertTrue(step(conn,job,{},offline))
        with connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT categorization_phase,categorization_cursor FROM finance.finance_ingest_jobs WHERE id=%s',(job,))
            checkpoint=cur.fetchone()
            self.assertEqual('core',checkpoint['categorization_phase'])
            self.assertIsNotNone(checkpoint['categorization_cursor'])
        # Fresh cache simulates a restart halfway through CORE; no model call is allowed.
        with connection(worker=True) as conn:self.assertTrue(step(conn,job,{},offline))
        offline.assert_not_called()
        with connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT categorization_phase FROM finance.finance_ingest_jobs WHERE id=%s',(job,))
            self.assertEqual('llm',cur.fetchone()['categorization_phase'])
            cur.execute('SELECT classification_source FROM finance.v_transactions WHERE id=%s',(matched,))
            self.assertEqual('MERCHANT',cur.fetchone()['classification_source'])
            cur.execute('SELECT count(*) AS n FROM finance.finance_categorization_results WHERE job_id=%s',(job,))
            self.assertEqual(1,cur.fetchone()['n'])
        # A fresh process restores the persistent LLM phase; failed inference publishes nothing.
        with self.assertRaises(LocalLLMUnavailable):
            with connection(worker=True) as conn:step(conn,job,{},offline)
        with self.admin.cursor() as cur:cur.execute('UPDATE finance.finance_ingest_jobs SET attempts=10 WHERE id=%s',(job,))
        with patch('finance_worker.gate',return_value=None),patch('core.finance.local_classification.step',side_effect=LocalLLMUnavailable('finance_local_llm_unavailable')):
            finance_worker.scan(Mock())
        with connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT status,waiting_reason,categorization_phase FROM finance.finance_ingest_jobs WHERE id=%s',(job,))
            row=cur.fetchone();self.assertEqual(('pending','waiting_for_local_llm','llm'),tuple(row.values()))
        online=Mock(return_value={'category':'vervoer','confidence':.9})
        with patch('finance_worker.gate',return_value=None),patch('core.finance.local_classification.step',side_effect=lambda conn,jid,cache:step(conn,jid,cache,online)):
            finance_worker.scan(Mock())
        self.assertEqual(1,online.call_count)
        with connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT status FROM finance.finance_ingest_jobs WHERE id=%s',(job,))
            self.assertEqual('done',cur.fetchone()['status'])
            cur.execute('SELECT count(*) AS n FROM finance.finance_categorization_results WHERE job_id=%s',(job,))
            self.assertEqual(2,cur.fetchone()['n'])
        # Rollback refuses active jobs and preserves completed audit records.
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='pending' WHERE id=%s",(job,))
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261005_add_finance_categorization_phases.sql').read_text())
        with self.admin.cursor() as cur:
            cur.execute('ROLLBACK')
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(job,))
            cur.execute(Path('database/migrations/rollback/20261005_add_finance_categorization_phases.sql').read_text())
            cur.execute(Path('database/migrations/20261005_add_finance_categorization_phases.sql').read_text())
            cur.execute('SELECT count(*) FROM finance.finance_categorization_results WHERE job_id=%s',(job,))
            self.assertEqual(2,cur.fetchone()[0])


    def test_98_bank_types_import_backfill_owner_priority_and_rollback(self):
        from core.finance.store import connection
        from core.finance.bank_types import backfill_one
        from tests.test_finance_bank_types import coded
        data=coded('7903').replace(b'SYNTHETIC-001',b'BANK-TYPE-TEST')
        # Emulate a historical import, with its original source preserved.
        with patch('core.finance.bank_types.persist'):
            result=self.import_file(data)
        self.assertEqual('imported',result['status'])
        with connection(worker=True) as conn:
            while backfill_one(conn): pass
        with self.admin.cursor() as cur:
            cur.execute("SELECT v.id,v.transaction_type,v.classification_source,v.category_code,t.record_id,r.batch_id FROM finance.v_transactions v JOIN finance.finance_transactions t ON t.id=v.id JOIN finance.finance_import_records r ON r.id=t.record_id WHERE r.private_data IS NOT NULL AND EXISTS(SELECT 1 FROM finance.finance_record_bank_references k WHERE k.record_id=r.id AND k.private_data IS NOT NULL) AND v.rule_version='bank-type-v1:card_payment'")
            row=cur.fetchone()
            self.assertIsNotNone(row)
            tid,kind,source,category,rid,bid=row
            self.assertEqual(('EXPENSE','RULE',None),(kind,source,category))
            cur.execute('SELECT count(*) FROM finance.finance_record_bank_types WHERE record_id=%s',(rid,))
            self.assertEqual(1,cur.fetchone()[0])
        with connection(worker=True) as conn:
            self.assertFalse(backfill_one(conn))
        self.assertTrue(self.import_file(data)['replay'])
        with self.admin.cursor() as cur:
            cur.execute("INSERT INTO finance.finance_review_events(transaction_id,transaction_type,classification_source,confirmed,actor,idempotency_key,payload_digest) VALUES (%s,'UNKNOWN','MANUAL',true,'owner',%s,'synthetic')",(tid,str(uuid.uuid4())))
            cur.execute('SELECT transaction_type,classification_source FROM finance.v_transactions WHERE id=%s',(tid,))
            self.assertEqual(('UNKNOWN','MANUAL'),cur.fetchone())
        import psycopg2
        for sql in ('DELETE FROM finance.finance_record_bank_types','TRUNCATE finance.finance_record_bank_types',
                    Path('database/migrations/rollback/20261006_add_finance_bank_types.sql').read_text()):
            with self.assertRaises(psycopg2.Error):
                with self.admin.cursor() as cur: cur.execute(sql)
            with self.admin.cursor() as cur: cur.execute('ROLLBACK')
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_transactions');before=cur.fetchone()[0]
            cur.execute('SELECT count(*) FROM finance.finance_transactions');self.assertEqual(before,cur.fetchone()[0])
            cur.execute('SELECT transaction_type FROM finance.v_transactions WHERE id=%s',(tid,))
            self.assertEqual('UNKNOWN',cur.fetchone()[0])


    def test_99_bank_types_new_import_conflict_and_inactive_evidence(self):
        from tests.test_finance_bank_types import coded
        ref=str(uuid.uuid4()).encode()
        data=coded('7903').replace(b'SYNTHETIC-001',ref)
        self.import_file(data)
        with self.admin.cursor() as cur:
            cur.execute("SELECT id,transaction_type,classification_source FROM finance.v_transactions WHERE rule_version='bank-type-v1:card_payment'")
            tid,kind,source=cur.fetchone()
            self.assertEqual(('EXPENSE','RULE'),(kind,source))
        # Same bank transaction and immutable money fields, contradictory bank metadata.
        self.import_file(data.replace(b'7903',b'7225'))
        with self.admin.cursor() as cur:
            cur.execute('SELECT transaction_type FROM finance.v_transactions WHERE id=%s',(tid,))
            self.assertEqual('UNKNOWN',cur.fetchone()[0])
            cur.execute("SELECT r.batch_id FROM finance.finance_transaction_sources s JOIN finance.finance_import_records r ON r.id=s.record_id JOIN finance.finance_record_bank_types k ON k.record_id=r.id WHERE s.transaction_id=%s AND k.transaction_type='CORRECTION'",(tid,))
            bid=str(cur.fetchone()[0])
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+bid+'/rollback',json={'confirm':True}).status_code)
        with self.admin.cursor() as cur:
            cur.execute('SELECT transaction_type FROM finance.v_transactions WHERE id=%s',(tid,))
            self.assertEqual('EXPENSE',cur.fetchone()[0])


    def test_zz_llm_toggle_core_without_model_finish_restart_and_inflight(self):
        from core.finance.store import connection,enqueue
        from core.finance.local_classification import step,LocalLLMPaused
        from tests.test_finance_bank_references import numbered
        def payment(description):
            self.import_file(numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99177,description=description))
            with self.admin.cursor() as cur:
                cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1')
                return str(cur.fetchone()[0])
        seed=payment('LIDL FILIAAL A>TESTSTAD')
        merchant=payment('LIDL FILIAAL B>TESTSTAD')
        unmatched=payment('SYNTHETIC UNMATCHED FOR TOGGLE')
        with self.admin.cursor() as cur:
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
            cur.execute("INSERT INTO finance.finance_review_events(transaction_id,category_code,transaction_type,classification_source,confirmed,actor,idempotency_key,payload_digest) VALUES (%s,'boodschappen','EXPENSE','MANUAL',true,'owner',%s,'synthetic')",(seed,str(uuid.uuid4())))
        def toggle(value):
            response=self.client.post('/api/v1/finance/classification-settings',json={'llm_enabled':value})
            self.assertEqual(200,response.status_code,response.text)
        def queue(*ids):
            with connection() as conn,conn.cursor() as cur:
                jid=enqueue(cur,'categorize')
                for tid in ids:
                    cur.execute('INSERT INTO finance.finance_categorization_targets VALUES (%s,%s)',(jid,tid))
                return jid
        toggle(False)
        self.assertEqual(422,self.client.post('/api/v1/finance/classification-settings',json={'llm_enabled':'false'}).status_code)
        with patch('core.finance.local_classification.settings',side_effect=AssertionError('CORE needs no model')):
            response=self.client.post('/api/v1/finance/categorization',json={})
            self.assertEqual(200,response.status_code,response.text)
            with self.admin.cursor() as cur:
                cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(response.json()['job_id'],))
            jid=queue(merchant,unmatched)
            for _ in range(3):
                try:
                    with connection(worker=True) as conn:more=step(conn,jid,{},lambda _:self.fail('LLM disabled'))
                    if not more:break
                except LocalLLMPaused:self.fail('Disabled LLM should finish')
            else:self.fail('Expected CORE completion')
        with self.admin.cursor() as cur:
            cur.execute('SELECT classification_source,category_code FROM finance.v_transactions WHERE id=%s',(merchant,))
            self.assertEqual(('MERCHANT','boodschappen'),cur.fetchone())
            cur.execute('SELECT count(*) FROM finance.finance_categorization_results WHERE job_id=%s',(jid,))
            self.assertEqual(1,cur.fetchone()[0])
        from finance_worker import scan
        with patch('finance_worker.gate',side_effect=AssertionError('Paused LLM must not start another attempt')):
            scan(None)
        with self.admin.cursor() as cur:
            cur.execute('SELECT status,attempts,waiting_reason FROM finance.finance_ingest_jobs WHERE id=%s',(jid,))
            self.assertEqual(('done',0,None),cur.fetchone())
        old_jid=jid
        toggle(True)
        with connection(worker=True) as conn:self.assertFalse(step(conn,old_jid,{},lambda _:self.fail('Completed job must not resume')))
        jid=queue(unmatched)
        with patch('core.finance.local_classification.settings',return_value=('http://192.168.1.2/v1','synthetic-model')):
            with connection(worker=True) as conn:step(conn,jid,{},lambda _:dict(category='vervoer',confidence=.9))
            with connection(worker=True) as conn:step(conn,jid,{},lambda _:dict(category='vervoer',confidence=.9))
        with self.admin.cursor() as cur:
            cur.execute('SELECT classification_source FROM finance.v_transactions WHERE id=%s',(unmatched,))
            self.assertEqual('AI',cur.fetchone()[0])
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(jid,))
        inflight=payment('SYNTHETIC INFLIGHT FOR TOGGLE')
        jid=queue(inflight)
        with connection(worker=True) as conn:step(conn,jid,{})  # CORE completes before LLM.
        def disable_during_request(_):
            toggle(False)
            return dict(category='vervoer',confidence=.9)
        with patch('core.finance.local_classification.settings',return_value=('http://192.168.1.2/v1','synthetic-model')):
            with self.assertRaises(LocalLLMPaused):
                with connection(worker=True) as conn:step(conn,jid,{},disable_during_request)
        with self.admin.cursor() as cur:
            cur.execute('SELECT review_id FROM finance.v_transactions WHERE id=%s',(inflight,))
            self.assertIsNone(cur.fetchone()[0])
            cur.execute('SELECT count(*) FROM finance.finance_classification_settings_events');before=cur.fetchone()[0]
        toggle(False)
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_classification_settings_events');self.assertEqual(before,cur.fetchone()[0])
        import psycopg2
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261006_add_finance_llm_toggle.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        toggle(True)


    def test_zz_own_transfer_classification_labels_groups_and_owner_priority(self):
        from core.finance.store import connection,enqueue
        from core.finance.crypto import encrypt
        from core.finance.local_classification import step
        from tests.test_finance_bank_references import numbered,account
        import psycopg2
        first,second=99451,99452
        self.import_file(numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=second))
        source=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=first,amount='4500.00')
        source=source.replace(b'</RltdPties>',('<CdtrAcct><Id><IBAN>'+account(second)+'</IBAN></Id></CdtrAcct></RltdPties>').encode())
        self.import_file(source)
        with self.admin.cursor() as cur:
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        with connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT id,account_id FROM finance.v_transactions WHERE amount=-4500 ORDER BY created_at DESC LIMIT 1');r=cur.fetchone();tid=str(r['id']);aid=r['account_id']
            cur.execute('SELECT id FROM finance.finance_accounts WHERE identity_key=%s',(__import__('core.finance.crypto',fromlist=['fingerprint']).fingerprint('account-v1',account(second)),));bid=cur.fetchone()['id']
            cur.execute('INSERT INTO finance.finance_wealth_groups DEFAULT VALUES RETURNING id');gid=cur.fetchone()['id']
            cur.execute("INSERT INTO finance.finance_wealth_group_events(group_id,private_data,actor,idempotency_key,payload_digest) VALUES (%s,%s,'owner',%s,'synthetic')",(gid,encrypt({'name':'Synthetic group'}),str(uuid.uuid4())))
            for acc,label in [(aid,'Synthetic checking'),(bid,'Synthetic savings')]:
                cur.execute("INSERT INTO finance.finance_account_name_events(account_id,private_data,actor,idempotency_key,payload_digest) VALUES (%s,%s,'owner',%s,'synthetic')",(acc,encrypt({'display_name':label}),str(uuid.uuid4())))
                cur.execute("INSERT INTO finance.finance_account_group_events(account_id,group_id,relationship,actor,idempotency_key,payload_digest) VALUES (%s,%s,'OWN','owner',%s,'synthetic')",(acc,gid,str(uuid.uuid4())))
            job=enqueue(cur,'categorize');cur.execute('INSERT INTO finance.finance_categorization_targets VALUES (%s,%s)',(job,tid))
        with patch('core.finance.local_classification.settings',side_effect=AssertionError('No model')):
            with connection(worker=True) as conn:step(conn,job,{},lambda _:self.fail('No inference'))
        response=self.client.get('/api/v1/finance/data?own_transfer=internal')
        self.assertEqual(200,response.status_code,response.text)
        row=next(r for r in response.json()['transactions'] if r['id']==tid)
        self.assertEqual(('TRANSFER','overboekingen','internal',False),(row['transaction_type'],row['category_code'],row['own_transfer_scope'],row['confirmed']))
        self.assertTrue(row['counter_account_label'].startswith('Synthetic savings'))
        self.assertEqual('Synthetische winkel',row['counterparty'])
        self.assertNotIn(tid,[r['id'] for r in self.client.get('/api/v1/finance/data?own_transfer=between_groups').json()['transactions']])
        self.assertEqual(422,self.client.get('/api/v1/finance/data?own_transfer=invalid').status_code)
        response=self.client.post('/api/v1/finance/transactions/'+tid+'/classification',json={'transaction_type':'EXPENSE','category':'overig','previous':row['review_id'],'key':str(uuid.uuid4())})
        self.assertEqual(200,response.status_code,response.text)
        with connection(worker=True) as conn:step(conn,job,{},lambda _:self.fail('No inference'))
        self.assertNotIn(tid,[r['id'] for r in self.client.get('/api/v1/finance/data?own_transfer=all').json()['transactions']])
        with self.admin.cursor() as cur:
            cur.execute('SELECT transaction_type,confirmed FROM finance.v_transactions WHERE id=%s',(tid,));self.assertEqual(('EXPENSE',True),cur.fetchone())
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id=%s',(tid,));self.assertEqual(2,cur.fetchone()[0])
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261010_add_finance_own_transfers.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')

    def test_zz_income_pattern_refinement_and_salary_without_llm(self):
        from core.finance.store import connection,enqueue
        from core.finance.local_classification import step
        from tests.test_finance_bank_references import numbered
        import psycopg2
        def payment(text,party='Synthetic Employer B.V.'):
            data=numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99601,description=text)
            data=data.replace(b'DBIT',b'CRDT').replace(b'<Cdtr>',b'<Dbtr>').replace(b'</Cdtr>',b'</Dbtr>').replace(b'Synthetische winkel',party.encode())
            self.import_file(data)
            with self.admin.cursor() as cur:
                cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');return str(cur.fetchone()[0])
        seed=payment('Rente over positief saldo tot 01-03-26','ASN Bank')
        target=payment('Rente over positief saldo tot 01-04-26','')
        salary=payment('Salaris Periode 7-2026 Synthetic')
        response=self.client.post('/api/v1/finance/transactions/'+seed+'/classification',json={'category':'inkomen','subcategory':'inkomen_rente','transaction_type':'INCOME','merchant':'ASN Bank','key':str(uuid.uuid4()),'previous':None})
        self.assertEqual(200,response.status_code,response.text)
        with connection(worker=True) as conn,conn.cursor() as cur:
            cur.execute("INSERT INTO finance.finance_review_events(transaction_id,category_code,transaction_type,classification_source,confirmed,actor,idempotency_key,payload_digest,model_version) VALUES (%s,'inkomen','INCOME','RULE',false,'finance-local',%s,'synthetic','finance-local-v1:core-rule-v1:bank_interest')",(target,str(uuid.uuid4())))
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        self.assertEqual(200,self.client.post('/api/v1/finance/classification-settings',json={'llm_enabled':False}).status_code)
        response=self.client.post('/api/v1/finance/categorization',json={});self.assertEqual(200,response.status_code,response.text)
        with self.admin.cursor() as cur:
            cur.execute('SELECT transaction_id::text FROM finance.finance_categorization_targets WHERE job_id=%s',(response.json()['job_id'],));targets={r[0] for r in cur.fetchall()}
            self.assertIn(target,targets);self.assertNotIn(seed,targets)
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(response.json()['job_id'],))
        with connection() as conn,conn.cursor() as cur:
            job=enqueue(cur,'categorize')
            for tid in (target,salary,seed):cur.execute('INSERT INTO finance.finance_categorization_targets VALUES (%s,%s)',(job,tid))
        with patch('core.finance.local_classification.settings',side_effect=AssertionError('No model')):
            for _ in range(5):
                with connection(worker=True) as conn:more=step(conn,job,{},lambda _:self.fail('No inference'))
                if not more:break
            else:self.fail('Job did not finish')
        with self.admin.cursor() as cur:
            cur.execute('SELECT subcategory_code,classification_source,rule_version,rule_review_id,merchant_id FROM finance.v_transactions WHERE id=%s',(target,));row=cur.fetchone()
            self.assertEqual(('inkomen_rente','MERCHANT','income-pattern-v1'),row[:3]);self.assertIsNotNone(row[3]);self.assertIsNotNone(row[4])
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id=%s',(target,));self.assertEqual(2,cur.fetchone()[0])
            cur.execute('SELECT subcategory_code,confirmed FROM finance.v_transactions WHERE id=%s',(seed,));self.assertEqual(('inkomen_rente',True),cur.fetchone())
            cur.execute('SELECT subcategory_code,transaction_type FROM finance.v_transactions WHERE id=%s',(salary,));self.assertEqual(('inkomen_salaris','INCOME'),cur.fetchone())
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(job,))
        response=self.client.get('/api/v1/finance/categorization-results',params={'job':job,'source':'core'})
        self.assertEqual(200,response.status_code,response.text)
        data=response.json();self.assertEqual(2,data['total']);self.assertEqual(50,data['page_size'])
        item=next(t for t in data['items'] if t['id']==target)
        self.assertEqual(('Inkomen','Inkomen / Rente','refined','Jouw voorbeeld','current'),tuple(item['result'][k] for k in ['before','assigned','kind','source','state']))
        self.assertEqual('Rente over positief saldo tot 01-04-26',item['description'])
        self.assertTrue(item['account_label']);self.assertNotIn('private_data',item);self.assertNotIn('fingerprint',item)
        self.assertEqual(0,self.client.get('/api/v1/finance/categorization-results',params={'job':job,'source':'llm'}).json()['total'])
        self.assertEqual([],self.client.get('/api/v1/finance/categorization-results',params={'job':job,'page':1}).json()['items'])
        self.assertEqual(422,self.client.get('/api/v1/finance/categorization-results?source=invalid').status_code)
        self.assertEqual(422,self.client.get('/api/v1/finance/categorization-results?page=-1').status_code)
        self.assertEqual(404,self.client.get('/api/v1/finance/categorization-results',params={'job':str(uuid.uuid4())}).status_code)
        response=self.client.post('/api/v1/finance/transactions/'+target+'/classification',json={'category':'inkomen','subcategory':'inkomen_salaris','transaction_type':'INCOME','previous':item['review_id'],'key':str(uuid.uuid4())})
        self.assertEqual(200,response.status_code,response.text)
        data=self.client.get('/api/v1/finance/categorization-results',params={'job':job}).json()
        corrected=next(t for t in data['items'] if t['id']==target)
        self.assertEqual(('Inkomen / Rente','Inkomen / Salaris','reviewed'),tuple(corrected['result'][k] for k in ['assigned','current','state']))
        with self.admin.cursor() as cur:
            cur.execute('SELECT r.batch_id FROM finance.finance_transactions t JOIN finance.finance_import_records r ON r.id=t.record_id WHERE t.id=%s',(target,));batch=str(cur.fetchone()[0])
        self.assertEqual(200,self.client.post('/api/v1/finance/imports/'+batch+'/rollback',json={'confirm':True}).status_code)
        data=self.client.get('/api/v1/finance/categorization-results',params={'job':job}).json()
        self.assertEqual('inactive',next(t for t in data['items'] if t['id']==target)['result']['state'])
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261016_add_finance_income_patterns.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')

    def test_zz_results_require_owner(self):
        from fastapi.testclient import TestClient
        with TestClient(self.client.app) as locked:
            self.assertEqual(401,locked.get('/api/v1/finance/categorization-results').status_code)

    def test_zzz_broad_local_rules_review_filter_and_owner_correction(self):
        from core.finance.store import connection,enqueue
        from core.finance.local_classification import step
        from tests.test_finance_bank_references import numbered
        with self.admin.cursor() as cur:
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        self.import_file(numbered(ref=str(uuid.uuid4()),message=str(uuid.uuid4()),n=99401,
                                  description='SYNTHETIC REFERENCES').replace(b'Synthetische winkel',b'Fietsaccuwinkel B.V.'))
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');tid=str(cur.fetchone()[0])
        with connection() as conn,conn.cursor() as cur:
            job=enqueue(cur,'categorize')
            cur.execute('INSERT INTO finance.finance_categorization_targets VALUES (%s,%s)',(job,tid))
        with patch('core.finance.local_classification.settings',side_effect=AssertionError('No model')):
            with connection(worker=True) as conn:step(conn,job,{},lambda _:self.fail('No inference'))
        response=self.client.get('/api/v1/finance/data?classification=local_rules')
        self.assertEqual(200,response.status_code,response.text)
        row=next(r for r in response.json()['transactions'] if r['id']==tid)
        self.assertEqual(('RULE','vervoer',False,'Vervoer of fietsenwinkel'),
                         (row['classification_source'],row['category_code'],row['confirmed'],row['local_rule']))
        events=self.client.get('/api/v1/finance/transactions/'+tid+'/classifications').json()['events']
        self.assertEqual('Vervoer of fietsenwinkel',events[0]['local_rule'])
        response=self.client.post('/api/v1/finance/transactions/'+tid+'/classification',json={
            'transaction_type':'EXPENSE','category':'vrije_tijd','subcategory':'','merchant':'',
            'previous':row['review_id'],'key':str(uuid.uuid4())})
        self.assertEqual(200,response.status_code,response.text)
        data=self.client.get('/api/v1/finance/data?classification=local_rules').json()
        self.assertNotIn(tid,[r['id'] for r in data['transactions']])
        with self.admin.cursor() as cur:
            cur.execute('SELECT category_code,classification_source,confirmed FROM finance.v_transactions WHERE id=%s',(tid,))
            self.assertEqual(('vrije_tijd','MANUAL',True),cur.fetchone())
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id=%s',(tid,))
            self.assertEqual(2,cur.fetchone()[0])
        import psycopg2
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261007_add_finance_local_rules.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')


    def test_zz_event_recognition_catalogue_history_and_owner_protection(self):
        from tests.test_finance_event_recognition import rent_xml
        from core.finance import local_classification as local
        from core.finance.store import connection,enqueue
        from unittest.mock import Mock
        from fastapi.testclient import TestClient
        import psycopg2
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        anonymous=TestClient(self.client.app)
        for path in ('/recognizers','/recognizers/asn-interest-6607/transactions'):
            self.assertEqual(401,anonymous.get('/api/v1/finance'+path).status_code)
        catalogue=self.client.get('/api/v1/finance/recognizers')
        self.assertEqual(200,catalogue.status_code,catalogue.text)
        self.assertIn('asn-interest-6607',[r['id'] for r in catalogue.json()['rules']])
        self.assertEqual(404,self.client.get('/api/v1/finance/recognizers/nonexistent/transactions').status_code)
        marker='event-'+str(uuid.uuid4())
        self.import_file(rent_xml(marker))
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');tid=str(cur.fetchone()[0])
        path='/api/v1/finance/recognizers/asn-interest-6607/transactions'
        preview=self.client.get(path)
        self.assertEqual(200,preview.status_code,preview.text)
        item=next(t for t in preview.json()['items'] if t['id']==tid)
        self.assertEqual(('ASN Bank','6607','eligible'),(item['recognized_counterparty'],item['evidence'][0]['proprietary'],item['status']))
        single=self.client.get('/api/v1/finance/transactions/'+tid)
        self.assertEqual(200,single.status_code,single.text)
        self.assertNotIn('private_data',single.json())
        self.assertEqual('ASN Bank',single.json()['recognized_counterparty'])
        with connection() as conn,conn.cursor() as cur:
            jid=enqueue(cur,'categorize')
            cur.execute('INSERT INTO finance.finance_categorization_targets(job_id,transaction_id) VALUES (%s,%s)',(jid,tid))
        infer=Mock(side_effect=AssertionError('No LLM'))
        with connection(worker=True) as conn:local.step(conn,jid,{},infer)
        infer.assert_not_called()
        current=self.client.get('/api/v1/finance/transactions/'+tid).json()
        self.assertEqual(('inkomen_rente','finance-local-v1:core-rule-v1:asn-interest-6607'),(current['subcategory_code'],current['model_version']))
        with connection(worker=True) as conn:local.step(conn,jid,{},infer)
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id=%s',(tid,));self.assertEqual(1,cur.fetchone()[0])
        approved=self.client.post('/api/v1/finance/transactions/'+tid+'/classification',json=dict(key=str(uuid.uuid4()),previous=current['review_id'],category='vrije_tijd',transaction_type='EXPENSE'))
        self.assertEqual(200,approved.status_code,approved.text)
        preview=self.client.get(path).json()
        self.assertEqual('manual_conflict',next(t for t in preview['items'] if t['id']==tid)['status'])
        with self.admin.cursor() as cur:
            cur.execute('SELECT confirmed,category_code FROM finance.v_transactions WHERE id=%s',(tid,));self.assertEqual((True,'vrije_tijd'),cur.fetchone())
        # An old payload can lack bank_codes while immutable backfilled evidence
        # remains available. No source files are opened during recognition.
        from dataclasses import asdict
        def legacy_payload(value):
            result=asdict(value);result.pop('bank_codes',None);return result
        with patch('core.finance.store.asdict',side_effect=legacy_payload):
            self.import_file(rent_xml('legacy-'+str(uuid.uuid4()),date='2022-01-05'))
        with self.admin.cursor() as cur:
            cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');legacy=str(cur.fetchone()[0])
        historical=self.client.get(path)
        self.assertEqual(200,historical.status_code,historical.text)
        self.assertTrue(any(t['id']==legacy for t in historical.json()['items']))
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(jid,))
        with connection() as conn,conn.cursor() as cur:
            legacy_job=enqueue(cur,'categorize')
            cur.execute('INSERT INTO finance.finance_categorization_targets(job_id,transaction_id) VALUES (%s,%s)',(legacy_job,legacy))
        with connection(worker=True) as conn:local.step(conn,legacy_job,{},infer)
        self.assertEqual('inkomen_rente',self.client.get('/api/v1/finance/transactions/'+legacy).json()['subcategory_code'])
        # Full count and spread across years, not just the most recent 50.
        import re
        prefix='spread-'+str(uuid.uuid4())
        entries=[]
        for i in range(55):
            source=rent_xml(prefix+'-'+str(i),date=f'{2010+i//12:04d}-{i%12+1:02d}-05')
            entries.append(re.search(b'<Ntry>.*?</Ntry>',source,re.S).group())
        base=rent_xml(prefix)
        spread=re.sub(b'<Ntry>.*?</Ntry>',b''.join(entries),base,flags=re.S)
        self.import_file(spread)
        preview=self.client.get(path)
        self.assertEqual(200,preview.status_code,preview.text)
        self.assertGreaterEqual(preview.json()['total'],57)
        self.assertEqual(50,len(preview.json()['items']))
        dates=[t['booking_date'] for t in preview.json()['items']]
        self.assertEqual('2010-01-05',min(dates));self.assertGreaterEqual(max(dates),'2026-09-05')
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261025_add_finance_event_recognition.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')

    def test_zzzz_owner_recognition_rules_party_selection_replay_and_future(self):
        from tests.test_finance_event_recognition import rent_xml
        from core.finance.store import connection,enqueue
        from core.finance import local_classification as local
        from core.finance.recognition_rules import automatic,MODEL
        from unittest.mock import Mock
        from fastapi.testclient import TestClient
        import psycopg2
        with self.admin.cursor() as cur:cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE status IN ('pending','running')")
        marker='OWNER-RULE-'+str(uuid.uuid4())
        def payment():
            source=rent_xml(str(uuid.uuid4())).replace(b'</Ntry>',('<AddtlNtryInf>'+marker+'</AddtlNtryInf></Ntry>').encode())
            self.import_file(source)
            with self.admin.cursor() as cur:
                cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');return str(cur.fetchone()[0])
        def visible(tid):
            response=self.client.get('/api/v1/finance/transactions/'+tid)
            self.assertEqual(200,response.status_code,response.text);return response.json()
        def owner(tid,name=''):
            before=visible(tid)
            response=self.client.post('/api/v1/finance/transactions/'+tid+'/classification',json=dict(key=str(uuid.uuid4()),previous=before['review_id'],category='inkomen',subcategory='inkomen_rente',transaction_type='INCOME',merchant=name))
            self.assertEqual(200,response.status_code,response.text)
        a,b,c=payment(),payment(),payment();owner(a);owner(c,'My confirmed bank')
        with self.admin.cursor() as cur:
            cur.execute("INSERT INTO finance.finance_review_events(transaction_id,category_code,subcategory_code,transaction_type,classification_source,confirmed,actor,idempotency_key,payload_digest,model_version) VALUES (%s,'inkomen','inkomen_rente','INCOME','RULE',false,'finance-local',%s,'synthetic','finance-local-v1:core-rule-v1:bank_interest')",(b,str(uuid.uuid4())))
        definition=dict(name='Synthetic bank name',module='finance',active=True,when={'all':[dict(field='description',op='contains',value=marker)]},set={'counterparty':'Synthetic Rule Bank'})
        base='/api/v1/finance/recognizer-rules'
        anonymous=TestClient(self.client.app);anonymous.headers['origin']='http://testserver'
        self.assertEqual(401,anonymous.get(base).status_code)
        self.assertEqual(401,anonymous.post(base+'/preview',json={'rule':definition}).status_code)
        self.assertEqual(422,self.client.post(base+'/preview',json={'rule':{**definition,'module':'workset'}}).status_code)
        def preview(rule=definition):
            response=self.client.post(base+'/preview',json={'rule':rule})
            self.assertEqual(200,response.status_code,response.text);return response.json()
        first=preview();self.assertEqual((3,2,1),(first['total'],first['counts']['eligible'],first['counts']['protected']))
        self.assertEqual({'counterparty':'Synthetic Rule Bank'},next(t for t in first['items'] if t['id']==a)['changes'])
        body=dict(rule=definition,rule_id=str(uuid.uuid4()),previous=None,key=str(uuid.uuid4()),snapshot=first['snapshot'],scope='selected',selection=[a])
        # Same fields, newer review: preview must be checked again before writing.
        owner(a)
        stale=self.client.post(base+'/apply',json=body)
        self.assertEqual(409,stale.status_code,stale.text)
        body['snapshot']=preview()['snapshot']
        saved=self.client.post(base+'/apply',json=body)
        self.assertEqual(200,saved.status_code,saved.text);self.assertEqual(1,saved.json()['applied'])
        self.assertEqual(saved.json(),self.client.post(base+'/apply',json=body).json())
        self.assertEqual(409,self.client.post(base+'/apply',json={**body,'selection':[b]}).status_code)
        row=visible(a);self.assertEqual(('Synthetic Rule Bank','inkomen_rente',True),(row['merchant'],row['subcategory_code'],row['confirmed']))
        self.assertIsNone(visible(b)['merchant']);self.assertEqual('My confirmed bank',visible(c)['merchant'])
        own=self.client.get(base).json()['rules'];self.assertTrue(any(r['rule_id']==body['rule_id'] for r in own))
        self.assertIn(body['rule_id'],[r['id'] for r in self.client.get('/api/v1/finance/recognizers').json()['rules']])
        with self.admin.cursor() as cur:
            cur.execute('SELECT private_data FROM finance.finance_recognition_rule_events WHERE id=%s',(saved.json()['event_id'],));self.assertNotIn(marker,cur.fetchone()[0])
        # A specific automatic category must not prevent applying a missing party.
        queued=self.client.post('/api/v1/finance/categorization',json={})
        self.assertEqual(200,queued.status_code,queued.text)
        with self.admin.cursor() as cur:
            cur.execute('SELECT 1 FROM finance.finance_categorization_targets WHERE job_id=%s AND transaction_id=%s',(queued.json()['job_id'],b));self.assertIsNotNone(cur.fetchone())
            cur.execute("UPDATE finance.finance_ingest_jobs SET status='done' WHERE id=%s",(queued.json()['job_id'],))
        future=payment()
        with connection() as conn,conn.cursor() as cur:
            jid=enqueue(cur,'categorize')
            for tid in (b,c,future):cur.execute('INSERT INTO finance.finance_categorization_targets(job_id,transaction_id) VALUES (%s,%s)',(jid,tid))
        infer=Mock(side_effect=AssertionError('No LLM'))
        with connection(worker=True) as conn:local.step(conn,jid,{},infer)
        infer.assert_not_called()
        self.assertEqual(('Synthetic Rule Bank','inkomen_rente'),(visible(b)['merchant'],visible(b)['subcategory_code']))
        self.assertEqual(('Synthetic Rule Bank',None,MODEL),(visible(future)['merchant'],visible(future)['category_code'],visible(future)['model_version']))
        self.assertEqual('My confirmed bank',visible(c)['merchant'])
        # All means all eligible matches, never the protected manual name.
        new=payment();included=payment();owner(included);all_rule={**definition,'exclude':[new]};all_preview=preview(all_rule)
        request=dict(rule=all_rule,rule_id=body['rule_id'],previous=saved.json()['event_id'],key=str(uuid.uuid4()),snapshot=all_preview['snapshot'],scope='all',selection=[])
        response=self.client.post(base+'/apply',json=request)
        self.assertEqual(200,response.status_code,response.text);self.assertEqual(2,response.json()['applied']);self.assertIsNone(visible(new)['merchant']);self.assertEqual('Synthetic Rule Bank',visible(included)['merchant'])
        # Editing requires the latest rule version; disabling affects future rounds.
        disable={**request,'rule':{**definition,'active':False},'scope':'none','snapshot':None,'key':str(uuid.uuid4())}
        self.assertEqual(409,self.client.post(base+'/apply',json=disable).status_code)
        disable['previous']=response.json()['event_id'];disabled=self.client.post(base+'/apply',json=disable)
        self.assertEqual(200,disabled.status_code,disabled.text)
        with connection(worker=True) as conn,conn.cursor() as cur:
            cur.execute('SELECT * FROM finance.v_transactions WHERE id=%s',(new,));self.assertIsNone(automatic(cur,cur.fetchone()))
        with self.admin.cursor() as cur:
            cur.execute('SELECT count(*) FROM finance.finance_review_events WHERE transaction_id=%s AND recognition_rule_event_id=%s',(a,saved.json()['event_id']));self.assertEqual(1,cur.fetchone()[0])
        with self.assertRaises(psycopg2.Error):
            with connection(worker=True) as conn,conn.cursor() as cur:
                cur.execute('INSERT INTO finance.finance_recognition_rule_events(rule_id,private_data,active,idempotency_key,payload_digest) VALUES (%s,%s,true,%s,%s)',(str(uuid.uuid4()),'synthetic encrypted rule',str(uuid.uuid4()),'synthetic'))
        with self.assertRaises(psycopg2.Error):
            with connection(worker=True) as conn,conn.cursor() as cur:
                cur.execute('SELECT merchant_id FROM finance.finance_recognition_rule_events WHERE id=%s',(saved.json()['event_id'],));merchant=cur.fetchone()['merchant_id']
                cur.execute("INSERT INTO finance.finance_review_events(transaction_id,transaction_type,merchant_id,classification_source,confirmed,actor,idempotency_key,payload_digest,model_version,recognition_rule_event_id) VALUES (%s,'INCOME',%s,'RULE',false,'finance-local',%s,'synthetic',%s,%s)",(new,merchant,str(uuid.uuid4()),MODEL,saved.json()['event_id']))
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute('DELETE FROM finance.finance_recognition_rule_events')
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')
        with self.assertRaises(psycopg2.Error):
            with self.admin.cursor() as cur:cur.execute(Path('database/migrations/rollback/20261025_add_finance_recognition_review.sql').read_text())
        with self.admin.cursor() as cur:cur.execute('ROLLBACK')

    def test_zzzzz_builtin_overview_approval_without_creating_own_rule(self):
        from tests.test_finance_event_recognition import rent_xml
        from fastapi.testclient import TestClient
        before=self.client.get('/api/v1/finance/recognizer-rules').json()['rules']
        def payment():
            self.import_file(rent_xml(str(uuid.uuid4())))
            with self.admin.cursor() as cur:
                cur.execute('SELECT id FROM finance.finance_transactions ORDER BY created_at DESC,id LIMIT 1');return str(cur.fetchone()[0])
        a,b,c=payment(),payment(),payment()
        initial=self.client.get('/api/v1/finance/transactions/'+a).json()
        # Already correct, but only automatically classified: must still be accorderable.
        response=self.client.post('/api/v1/finance/transactions/'+a+'/classification',json=dict(key=str(uuid.uuid4()),previous=initial['review_id'],category='inkomen',subcategory='inkomen_rente',transaction_type='INCOME',merchant='ASN Bank'))
        self.assertEqual(200,response.status_code,response.text)
        with self.admin.cursor() as cur:
            cur.execute('SELECT merchant_id FROM finance.v_transactions WHERE id=%s',(a,));merchant=cur.fetchone()[0]
        # A separate fresh transaction has the same automatic values.
        aligned=payment()
        with self.admin.cursor() as cur:
            cur.execute("INSERT INTO finance.finance_review_events(transaction_id,category_code,subcategory_code,transaction_type,merchant_id,classification_source,confirmed,actor,idempotency_key,payload_digest,model_version) VALUES (%s,'inkomen','inkomen_rente','INCOME',%s,'RULE',false,'finance-local',%s,'synthetic','finance-local-v1:core-rule-v1:bank_interest')",(aligned,merchant,str(uuid.uuid4())))
        row=self.client.get('/api/v1/finance/transactions/'+c).json()
        self.assertEqual(200,self.client.post('/api/v1/finance/transactions/'+c+'/classification',json=dict(key=str(uuid.uuid4()),previous=row['review_id'],category='vrije_tijd',transaction_type='EXPENSE',merchant='Other bank')).status_code)
        url='/api/v1/finance/recognizers/asn-interest-6607'
        preview=self.client.get(url+'/transactions');self.assertEqual(200,preview.status_code,preview.text)
        approval=preview.json()['approval']
        body={**approval,'key':str(uuid.uuid4()),'scope':'selected','selection':[aligned,b]}
        anonymous=TestClient(self.client.app);anonymous.headers['origin']='http://testserver'
        self.assertEqual(401,anonymous.post(url+'/approve',json=body).status_code)
        self.assertEqual(409,self.client.post(url+'/approve',json={**body,'snapshot':'0'*64}).status_code)
        self.assertEqual(409,self.client.post(url+'/approve',json={**body,'selection':[c]}).status_code)
        saved=self.client.post(url+'/approve',json=body)
        self.assertEqual(200,saved.status_code,saved.text);self.assertEqual(2,saved.json()['applied'])
        self.assertEqual(saved.json(),self.client.post(url+'/approve',json=body).json())
        self.assertEqual(before,self.client.get('/api/v1/finance/recognizer-rules').json()['rules'])
        for tid in (aligned,b):
            row=self.client.get('/api/v1/finance/transactions/'+tid).json()
            self.assertEqual(('ASN Bank','inkomen_rente',True),(row['merchant'],row['subcategory_code'],row['confirmed']))
        self.assertEqual('vrije_tijd',self.client.get('/api/v1/finance/transactions/'+c).json()['category_code'])
        history=self.client.get('/api/v1/finance/transactions/'+aligned+'/classifications').json()['events']
        self.assertEqual('ASN Bank · ontvangen rente',history[0]['recognition_rule_name'])

if __name__=='__main__': unittest.main()
