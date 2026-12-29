"""Owner-only Finance API. Existing CORE serves layout and source identity."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time
import uuid

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from core.finance.crypto import canonical, decrypt, encrypt, fingerprint, secret
from core.finance.account_names import account_view, normalize_name
from core.finance.periods import period_bounds
from core.finance.suggestions import identity as merchant_identity, METHOD as SUGGESTION_METHOD, MAX_SCAN, recognized_merchant
from core.finance.classification import merchant_name, merchant_id, validate_category, conflicts, insert_suggestion, predecessor, insert_manual, insert_manual_batch
from core.finance.account_groups import groups as wealth_groups, accounts as managed_accounts, group_name, RELATIONSHIPS, transfer_scope, internal_transfer_group
from core.finance.store import connection, enqueue, event, publish_record, IMPORT_LOCK, ImportEventConflict

router = APIRouter()
ASSETS = Path(__file__).parent/'static'
COOKIE = 'core_finance_session'
SESSION_TTL = 3600
_attempts = {}


def uid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError,TypeError):
        raise HTTPException(422,'invalid_id') from None


def owner(request):
    if os.getenv('CORE_FINANCE_ENABLED','false').lower() != 'true':
        raise HTTPException(503,'finance_disabled')
    try:
        value=Fernet(secret()['session_key'].encode()).decrypt(request.cookies.get(COOKIE,'').encode(),ttl=SESSION_TTL)
        if value != b'owner':
            raise ValueError()
    except (InvalidToken,ValueError,KeyError,OSError):
        raise HTTPException(401,'finance_locked') from None
    return 'owner'


async def finance_boundary(request, call_next):
    if not request.url.path.startswith('/api/v1/finance'):
        return await call_next(request)
    try:
        if request.method not in ('GET','HEAD'):
            # Require a browser same-origin JSON request (also protects login CSRF).
            if request.headers.get('origin') != str(request.base_url).rstrip('/'):
                raise HTTPException(403,'same_origin_required')
            limit=65536 if request.url.path.startswith('/api/v1/finance/recognizer-rules/') else 8192
            if int(request.headers.get('content-length','0')) > limit:
                raise HTTPException(413,'request_too_large')
        if request.url.path != '/api/v1/finance/session':
            owner(request)
        response=await call_next(request)
    except ImportEventConflict:
        response=JSONResponse({'detail':'idempotency_conflict'},status_code=409)
    except HTTPException as exc:
        response=JSONResponse({'detail':exc.detail},status_code=exc.status_code)
    except Exception:
        # Deliberately do not emit exception repr, SQL, path, request or bank data.
        response=JSONResponse({'detail':'finance_unavailable'},status_code=503)
    response.headers['Cache-Control']='no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    return response


@router.get('/corefinance')
def page():
    return FileResponse(ASSETS/'finance.html',headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})


@router.post('/api/v1/finance/session')
def login(request: Request,payload:dict=Body(...)):
    if os.getenv('CORE_FINANCE_ENABLED','false').lower() != 'true':
        raise HTTPException(503,'finance_disabled')
    host=request.client.host if request.client else 'unknown'
    now=time.monotonic()
    recent=[t for t in _attempts.get(host,[]) if now-t<300]
    if len(recent)>=10:
        raise HTTPException(429,'try_later')
    _attempts[host]=recent+[now]
    supplied=str(payload.get('code',''))
    if not hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(),secret()['access_hash']):
        raise HTTPException(401,'invalid_code')
    _attempts.pop(host,None)
    response=JSONResponse({'status':'unlocked'})
    response.set_cookie(COOKIE,Fernet(secret()['session_key'].encode()).encrypt(b'owner').decode(),
        httponly=True,samesite='strict',secure=request.url.scheme=='https',max_age=SESSION_TTL,path='/api/v1/finance')
    return response


@router.delete('/api/v1/finance/session')
def logout():
    response=JSONResponse({'status':'locked'})
    response.delete_cookie(COOKIE,path='/api/v1/finance')
    return response


def serial(row):
    return {key:(str(value) if value is not None else None) for key,value in row.items()}


def transaction(row):
    result=serial(row)
    payload=decrypt(row['private_data'])
    result.pop('private_data',None)
    result.pop('fingerprint',None)
    result.pop('merchant_data',None)
    result['merchant']=decrypt(row['merchant_data']).get('name') if row.get('merchant_data') else None
    result['confirmed']=bool(row.get('confirmed'))
    result['confidence']=float(row['confidence']) if row.get('confidence') is not None else None
    from core.finance.local_rules import LABELS
    version=row.get('model_version') or ''
    result['local_rule']=LABELS.get(version.removeprefix('finance-local-v1:core-rule-v1:')) if version.startswith('finance-local-v1:core-rule-v1:') else None
    if version=='finance-local-v1:owner-rule-v1':result['local_rule']='Eigen herkenningsregel'
    result['merchant_suggestion']=recognized_merchant(payload)
    result.update({key:payload[key] for key in ('description','counterparty','counteraccount','details')})
    from core.finance.event_recognition import match
    recognized=match(row,payload)
    result['recognized_counterparty']=recognized['counterparty'] if recognized else None
    result['recognizer_id']=recognized['id'] if recognized else None
    return result


@router.get('/api/v1/finance/recognizers')
def recognizers():
    from core.finance.event_recognition import CATALOGUE, VERSION
    from core.finance.local_rules import RULES
    rules=[{**r,'version':VERSION,'origin':'Officiële ASN-bankcodes',
            'conditions':[f"Issuer: {r['issuer']}",f"Bankcode: {r['code']}",'Bijschrijving in EUR; geen terugboeking',
                          'Geen tegenstrijdige ISO-codes of meerdere transactiedetails'],
            'result':'Inkomsten · Inkomen / Rente · '+r['counterparty']} for r in CATALOGUE['rules']]
    rules.extend(dict(id='local-'+key,name=label,version='core-rule-v1',origin='Bestaande CORE-herkenning',
                      conditions=['Afschrijving of ondersteunde terugbetaling','Herkenbare winkelnaam in tegenpartij, pinomschrijving of domein'],technical_pattern=pattern,
                      result='Hoofdcategorie: '+category) for key,category,label,pattern in RULES)
    rules.extend([
        dict(id='local-salary',name='Salaris ontvangen',version='core-rule-v1',origin='Bestaande CORE-herkenning',
             conditions=['Bijschrijving met salarisomschrijving en herkenbare tegenpartij','Menselijke inkomensvoorbeelden gaan voor'],result='Inkomen / Salaris'),
        dict(id='local-known_account_transfer',name='Eigen overboekingen',version='core-rule-v1',origin='Ingebouwde CORE-herkenner',
             conditions=['Bekende CORE-tegenrekening','Rekeninglabels en huidige vermogensgroep bepalen de weergave'],result='Eigen overboeking')])
    for key,name,conditions,result in (
        ('bank_interest','Bankrente ontvangen',['Bijschrijving met bankbewijs of herkenbare renteomschrijving','Menselijke inkomensvoorbeelden gaan voor'],'Inkomen; waar beschikbaar Inkomen / Rente'),
        ('bank_costs','Bankkosten',['Afschrijving die de bestaande bankherkenning als bankkosten aanmerkt'],'Financieel'),
        ('benefit','Uitkering',['Bijschrijving van een herkenbare UWV-tegenpartij'],'Inkomen')):
        rules.append(dict(id='local-'+key,name=name,conditions=conditions,result=result,version='core-rule-v1',origin='Bestaande CORE-herkenning'))
    from core.finance.recognition_rules import current
    with connection() as conn,conn.cursor() as cur:
        for r in current(cur):
            rules.append(dict(id=str(r['rule_id']),rule_id=str(r['rule_id']),event_id=str(r['id']),definition=r['rule'],
                              name=r['rule']['name'],origin='Eigen regel',version=str(r['sequence_no']),editable=True))
    return {'rules':rules,'editable':True,'message':'Maak een eigen regel of bewerk een opgeslagen regel. Ingebouwde herkenners blijven behouden.'}


@router.get('/api/v1/finance/recognizer-rules')
def owner_recognition_rules():
    from core.finance.recognition_rules import current
    with connection() as conn,conn.cursor() as cur:
        rules=[{'rule_id':str(r['rule_id']),'event_id':str(r['id']),'rule':r['rule']} for r in current(cur)]
        cur.execute('SELECT id,code,name,parent_id,transaction_type FROM finance.finance_categories WHERE active ORDER BY code')
        return {'rules':rules,'categories':[serial(c) for c in cur.fetchall()],'accounts':managed_accounts(cur)}


@router.post('/api/v1/finance/recognizer-rules/preview')
def preview_owner_recognition_rule(body:dict=Body(...)):
    from core.finance.recognition_rules import preview
    rule=body.get('rule')
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        results,snapshot=preview(cur,rule)
        accounts={a['id']:a['label'] for a in managed_accounts(cur)}
        count=len(results);indices=range(count) if count<=50 else [i*(count-1)//49 for i in range(50)]
        items=[]
        for i in indices:
            row,payload,decision=results[i]
            item=transaction(row)
            item.update(account_label=accounts.get(str(row['account_id']),'Rekening'),changes=decision['changes'],status=decision['status'],
                        current_merchant=decrypt(row['merchant_data']).get('name') if row.get('merchant_data') else None)
            items.append(item)
        counts={s:sum(d['status']==s for _,_,d in results) for s in ('eligible','aligned','protected','invalid_category','needs_category')}
        return {'snapshot':snapshot,'total':count,'counts':counts,'items':items,'preview_size':50}


def recognition_selection(body,allow_none=True):
    scope=body.get('scope');selection=body.get('selection',[]);snapshot=body.get('snapshot')
    if scope not in ('none','selected','all') or not isinstance(selection,list) or len(selection)>50 or len(set(map(str,selection)))!=len(selection):
        raise HTTPException(422,'invalid_recognition_selection')
    selection=sorted(uid(v) for v in selection)
    if scope=='selected' and not selection:raise HTTPException(422,'invalid_recognition_selection')
    if scope!='selected' and selection:raise HTTPException(422,'invalid_recognition_selection')
    if scope!='none' and (not isinstance(snapshot,str) or len(snapshot)!=64):raise HTTPException(422,'invalid_recognition_selection')
    if not allow_none and scope=='none':raise HTTPException(422,'invalid_recognition_selection')
    return scope,selection,snapshot


@router.post('/api/v1/finance/recognizer-rules/apply')
def apply_owner_recognition_rule(body:dict=Body(...)):
    from core.finance.recognition_rules import save_and_apply
    rid=uid(body.get('rule_id'));key=uid(body.get('key'))
    previous=uid(body['previous']) if body.get('previous') else None
    scope,selection,snapshot=recognition_selection(body)
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(%s)',(IMPORT_LOCK,))
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        return save_and_apply(cur,body.get('rule'),rid,previous,key,snapshot,scope,selection)


@router.post('/api/v1/finance/recognizers/{recognizer_id}/approve')
def approve_builtin_recognizer(recognizer_id:str,body:dict=Body(...)):
    from core.finance.recognition_rules import builtin_definition,save_and_apply
    definition,rid=builtin_definition(recognizer_id)
    key=uid(body.get('key'));previous=uid(body['previous']) if body.get('previous') else None
    scope,selection,snapshot=recognition_selection(body,allow_none=False)
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(%s)',(IMPORT_LOCK,))
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        return save_and_apply(cur,definition,rid,previous,key,snapshot,scope,selection,allow_builtin=True)


@router.get('/api/v1/finance/transactions/{transaction_id}')
def transaction_detail(transaction_id:str):
    from core.finance.own_transfers import display
    from core.finance.event_recognition import hydrate,match
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SELECT * FROM finance.v_transactions WHERE id=%s',(uid(transaction_id),))
        row=cur.fetchone()
        if not row:raise HTTPException(404,'transaction_not_found')
        item=transaction(row)
        rule=match(row,hydrate(cur,row,decrypt(row['private_data'])))
        if rule:item.update(recognized_counterparty=rule['counterparty'],recognizer_id=rule['id'])
        item.update(display(row,item,transfer_scope(cur),managed_accounts(cur),wealth_groups(cur)))
        return item


@router.get('/api/v1/finance/recognizers/{recognizer_id}/transactions')
def recognizer_transactions(recognizer_id:str):
    from core.finance.event_recognition import CATALOGUE,match,hydrate_many
    from core.finance.recognition_rules import builtin_definition,plan,preview_snapshot
    known={r['id']:r for r in recognizers()['rules']}
    if recognizer_id not in known:raise HTTPException(404,'recognizer_not_found')
    rule=next((r for r in CATALOGUE['rules'] if r['id']==recognizer_id),None)
    definition,rid=builtin_definition(recognizer_id)
    predicate='t.amount>0' if rule else 't.model_version=%s'
    params=() if rule else ('finance-local-v1:core-rule-v1:'+recognizer_id.removeprefix('local-'),)
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        cur.execute('SELECT count(*) AS n FROM finance.v_transactions t WHERE '+predicate,params)
        if cur.fetchone()['n']>MAX_SCAN:raise HTTPException(422,'recognizer_scan_limit')
        cur.execute('SELECT t.* FROM finance.v_transactions t WHERE '+predicate+' ORDER BY t.booking_date,t.id',params)
        rows=cur.fetchall();matching=[];missing=0;decisions=[]
        cur.execute('SELECT id,code,name,parent_id,transaction_type,active FROM finance.finance_categories')
        categories=cur.fetchall();names={c['code']:c['name'] for c in categories}
        payloads=hydrate_many(cur,rows)
        counts={k:0 for k in ('eligible','aligned','manual','manual_conflict','protected','applied')}
        for row in rows:
            payload=payloads[str(row['id'])]
            if rule:
                if not any(any(c.values()) for c in payload.get('bank_codes') or []):missing+=1
                if not match(row,payload):continue
            decision=plan(row,payload,definition,categories,owner_confirmation=True)
            if decision:
                decisions.append((row,payload,decision))
                status=decision['status']
                if status=='aligned':status='manual' if row.get('confirmed') else 'aligned'
                if status not in counts:status='protected'
                if status=='protected' and row.get('confirmed'):status='manual_conflict'
            else:status='protected'
            counts[status]+=1
            matching.append((row,payload,status))
        # Full total, at most 50 examples evenly distributed over the period.
        total=len(matching)
        indices=range(total) if total<=50 else [i*(total-1)//49 for i in range(50)]
        accounts={a['id']:a['label'] for a in managed_accounts(cur)}
        items=[]
        for i in indices:
            row,payload,status=matching[i]
            items.append({'id':str(row['id']),'booking_date':str(row['booking_date']),'amount':str(row['amount']),
                          'account_label':accounts.get(str(row['account_id']),'Rekening'),
                          'bank_counterparty':payload.get('counterparty') or 'Niet aangeleverd',
                          'description':payload.get('description') or '',
                          'recognized_counterparty':rule['counterparty'] if rule else None,
                          'current_category':' / '.join(names.get(row.get(k),row.get(k)) for k in ('category_code','subcategory_code') if row.get(k)) or 'Zonder categorie',
                          'status':status,'applied':row.get('model_version')=='finance-local-v1:core-rule-v1:'+recognizer_id.removeprefix('local-'),
                          'evidence':[{k:c.get(k,'') for k in ('issuer','proprietary','domain','family','subfamily')} for c in payload.get('bank_codes',[])] if rule else []})
        cur.execute('SELECT id FROM finance.finance_recognition_rule_events WHERE rule_id=%s ORDER BY sequence_no DESC LIMIT 1',(rid,))
        receipt=cur.fetchone()
        return {'rule':known[recognizer_id],'items':items,'total':total,'counts':counts,'missing_evidence':missing,
                'approval':{'snapshot':preview_snapshot(definition,decisions),'previous':str(receipt['id']) if receipt else None},
                'page_size':50,'mode':'matching' if rule else 'applied',
                'message':'Selecteer transacties om deze herkenning direct te accorderen. Handmatige beoordelingen blijven beschermd.'}


@router.get('/api/v1/finance/data')
def data(account:str='',month:str='',category:str='',page:int=0,sort:str='booking_date',direction:str='desc',year:str='',date_from:str='',date_to:str='',transaction_type:str='',subcategory:str='',group:str='',classification:str='',own_transfer:str=''):
    columns={'booking_date':'t.booking_date','amount':'t.amount',
             'category':"lower(COALESCE(c.label,'Nog te categoriseren'))"}
    if sort not in (*columns,'counterparty','description') or direction not in ('asc','desc'):
        raise HTTPException(422,'invalid_sort')
    clauses,params=['true'],[]
    if classification not in ('','local_rules','automatic','manual'):raise HTTPException(422,'invalid_classification_filter')
    if own_transfer not in ('','all','internal','between_groups','unassigned'):raise HTTPException(422,'invalid_transfer_filter')
    if classification=='local_rules':
        clauses.append("t.classification_source='RULE' AND t.model_version LIKE %s AND NOT t.confirmed")
        params.append('finance-local-v1:%')
    elif classification=='automatic':clauses.append('t.category_code IS NOT NULL AND NOT t.confirmed')
    elif classification=='manual':clauses.append('t.confirmed AND t.review_id IS NOT NULL')
    if group:
        if group=='unassigned':clauses.append('t.account_id IN (SELECT account_id FROM finance.v_account_groups WHERE group_id IS NULL)')
        else:
            group=uid(group)
            clauses.append('t.account_id IN (SELECT account_id FROM finance.v_account_groups WHERE group_id=%s)');params.append(group)
    if account:
        clauses.append('t.account_id=%s'); params.append(uid(account))
    try:
        bounds=period_bounds(month,year,date_from,date_to)
    except ValueError:
        raise HTTPException(422,'invalid_period') from None
    if bounds:
        clauses.append('t.booking_date >= %s AND t.booking_date <= %s')
        params.extend(bounds)
    if category:
        if category=='uncategorized': clauses.append('t.category_code IS NULL')
        else: clauses.append('t.category_code=%s');params.append(category)
    if transaction_type:
        clauses.append('t.transaction_type=%s');params.append(transaction_type)
    if subcategory:
        clauses.append('t.subcategory_code=%s');params.append(subcategory)
    if not 0<=page<=100000:
        raise HTTPException(422,'invalid_page')
    where=' AND '.join(clauses)
    with connection() as conn, conn.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        groups=wealth_groups(cur)
        if group and group!='unassigned' and not any(g['id']==group for g in groups):raise HTTPException(404,'group_not_found')
        # Complete, authenticated metadata lets dependent filters update without another request.
        all_accounts=managed_accounts(cur)
        scope=transfer_scope(cur)
        from core.finance.own_transfers import display as transfer_display
        def present(row):
            result=transaction(row)
            result.update(transfer_display(row,result,scope,all_accounts,groups))
            return result
        accounts=all_accounts
        if group:
            accounts=[a for a in accounts if (a['group_id'] is None if group=='unassigned' else a['group_id']==group)]
        cur.execute('SELECT * FROM finance.finance_categories ORDER BY sort_order,name')
        categories=cur.fetchall()
        cur.execute('SELECT * FROM finance.finance_transaction_types ORDER BY code')
        transaction_types=cur.fetchall()
        cur.execute("SELECT DISTINCT account_id,to_char(booking_date,'YYYY-MM') AS month FROM finance.v_transactions ORDER BY month DESC")
        periods_by_account={a['id']:[] for a in all_accounts}
        for r in cur.fetchall():periods_by_account[str(r['account_id'])].append(r['month'])
        months=sorted({m for a in accounts if not account or a['id']==account
                       for m in periods_by_account[a['id']]},reverse=True)
        if own_transfer:
            # Encrypted counteraccounts are matched locally; only UUIDs enter SQL.
            cur.execute(f'SELECT t.* FROM finance.v_transactions t WHERE {where}',params)
            matched=[]
            for candidate in cur.fetchall():
                if candidate['transaction_type']!='TRANSFER':continue
                info=transfer_display(candidate,decrypt(candidate['private_data']),scope,all_accounts,groups)
                if info and (own_transfer=='all' or info['own_transfer_scope']==own_transfer):matched.append(str(candidate['id']))
            where+=' AND t.id=ANY(%s::uuid[])';params.append(matched)
        cur.execute(f'''SELECT count(*) AS total,coalesce(sum(amount) FILTER(WHERE amount>0),0) AS credits,
            coalesce(sum(amount) FILTER(WHERE amount<0),0) AS debits,coalesce(sum(amount),0) AS net,
            count(*) FILTER(WHERE category_code IS NULL) AS uncategorized,
            count(*) FILTER(WHERE transaction_type='UNKNOWN') AS unknown_type,
            coalesce(-sum(amount) FILTER(WHERE transaction_type IN (SELECT code FROM finance.finance_transaction_types WHERE counts_as_expense)),0) AS expenses,
            coalesce(sum(amount) FILTER(WHERE transaction_type IN (SELECT code FROM finance.finance_transaction_types WHERE counts_as_income)),0) AS income,
            coalesce(-sum(amount) FILTER(WHERE amount<0 AND transaction_type='TRANSFER'),0) AS transfer_out
            FROM finance.v_transactions t WHERE {where}''',params)
        totals=serial(cur.fetchone())
        if sort in ('counterparty','description'):
            # Text remains encrypted at rest. Sort the complete filtered selection
            # locally, then paginate; never create a plaintext search/sort index.
            cur.execute(f'SELECT t.* FROM finance.v_transactions t WHERE {where} ORDER BY t.id',params)
            ranked=[(r['id'],str((present(r).get('counter_account_label') if sort=='counterparty' else None) or decrypt(r['private_data']).get(sort) or '').casefold()) for r in cur.fetchall()]
            ranked.sort(key=lambda item:item[1],reverse=direction=='desc')
            ids=[str(item[0]) for item in ranked[page*100:(page+1)*100]]
            if ids:
                cur.execute('SELECT t.* FROM finance.v_transactions t WHERE t.id=ANY(%s::uuid[])',(ids,))
                by_id={str(r['id']):present(r) for r in cur.fetchall()}
                rows=[by_id[i] for i in ids]
            else: rows=[]
        else:
            # Date ties retain the original source order in either date direction.
            # The initial record remains stable even when duplicate evidence is added.
            joins=''
            tie_break='t.id'
            if sort=='booking_date':
                joins='''JOIN finance.finance_import_records r ON r.id=t.record_id
                    JOIN finance.finance_import_batches b ON b.id=r.batch_id
                    JOIN finance.finance_source_documents s ON s.id=b.source_id'''
                tie_break="""s.file_id ASC,
                    substring(r.locator from '^stmt:([0-9]+)/entry:')::integer ASC NULLS LAST,
                    substring(r.locator from '/entry:([0-9]+)$')::integer ASC NULLS LAST,t.id"""
            # SQL fragments are selected internally; user input is allowlisted above.
            cur.execute(f'''SELECT t.* FROM finance.v_transactions t {joins}
                LEFT JOIN finance.finance_categories c ON c.code=t.category_code WHERE {where}
                ORDER BY {columns[sort]} {direction} NULLS LAST,{tie_break} LIMIT 100 OFFSET %s''',params+[page*100])
            rows=[present(r) for r in cur.fetchall()]
        # Use source links (including duplicates) and immutable transactions so rollback retains history.
        cur.execute('''SELECT b.*,e.imported_at,e.rolled_back_at,t.last_transaction_date
            FROM (SELECT * FROM finance.v_import_status ORDER BY created_at DESC,id LIMIT 100) b
            LEFT JOIN LATERAL (SELECT min(created_at) FILTER(WHERE status IN ('imported','partial')) AS imported_at,
                max(created_at) FILTER(WHERE status='rolled_back') AS rolled_back_at
                FROM finance.finance_import_events WHERE batch_id=b.id) e ON true
            LEFT JOIN LATERAL (SELECT max(t.booking_date) AS last_transaction_date
                FROM finance.finance_import_records r
                JOIN finance.finance_transaction_sources s ON s.record_id=r.id
                JOIN finance.finance_transactions t ON t.id=s.transaction_id
                WHERE r.batch_id=b.id) t ON true ORDER BY b.created_at DESC,b.id''')
        imports=[serial(r) for r in cur.fetchall()]
        cur.execute('''SELECT j.*,
            (SELECT count(*) FROM finance.finance_categorization_targets t WHERE t.job_id=j.id) AS target_count,
            (SELECT count(*) FROM finance.finance_categorization_targets t WHERE t.job_id=j.id
                AND (j.categorization_phase='llm' OR t.transaction_id<=j.categorization_cursor)) AS core_scanned,
            (SELECT count(*) FROM finance.finance_categorization_results r WHERE r.job_id=j.id) AS processed,
            (SELECT count(*) FROM finance.finance_categorization_results r WHERE r.job_id=j.id AND r.status='classified') AS classified
            FROM finance.finance_ingest_jobs j ORDER BY requested_at DESC LIMIT 5''')
        jobs=[serial(r) for r in cur.fetchall()]
        cur.execute('''SELECT count(*) AS n FROM finance.finance_import_records r JOIN finance.v_import_status b ON b.id=r.batch_id
            WHERE r.initial_outcome='unresolved' AND b.status IN ('partial','imported')
            AND NOT EXISTS(SELECT 1 FROM finance.finance_duplicate_events e WHERE e.record_id=r.id)''')
        unresolved=cur.fetchone()['n']
        from core.finance.balances import overview as balance_overview
        bank_balances=balance_overview(cur,[a for a in accounts if not account or a['id']==account],
                                       str(bounds[1]) if bounds else None,groups=groups)
        from core.finance.classification_settings import llm_enabled
        use_llm=llm_enabled(cur)
    return {'accounts':accounts,'all_accounts':all_accounts,'periods_by_account':periods_by_account,'groups':groups,'group':group,'categories':categories,'transaction_types':transaction_types,'months':months,'years':sorted({m[:4] for m in months},reverse=True),'totals':totals,'transactions':rows,
        'imports':imports,'jobs':jobs,'unresolved':unresolved,'page':page,'currency':'EUR','sort':sort,'direction':direction,'bank_balances':bank_balances,'llm_enabled':use_llm}


@router.post('/api/v1/finance/import')
def request_import():
    with connection() as conn, conn.cursor() as cur:
        job=enqueue(cur)
    return {'job_id':job,'status':'pending'}


@router.post('/api/v1/finance/recurring/detect')
def request_recurring_detection():
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-job-enqueue'))")
        cur.execute("SELECT id,job_kind FROM finance.finance_ingest_jobs WHERE status IN ('pending','running')")
        active=cur.fetchone()
        if active and active['job_kind']!='recurring':raise HTTPException(409,'finance_job_busy')
        job=enqueue(cur,'recurring')
    return {'job_id':job,'status':'pending'}


@router.get('/api/v1/finance/recurring')
def recurring_patterns(account:str='',page:int=0,status:str='all',focus:str=''):
    from core.finance.recurring import patterns
    if not 0<=page<=10000:raise HTTPException(422,'invalid_page')
    account=uid(account) if account else None
    with connection() as conn,conn.cursor() as cur:
        if status not in ('all','proposed','confirmed','rejected','inactive'):raise HTTPException(422,'invalid_recurring_status')
        return patterns(cur,account,page,status,uid(focus) if focus else None)


@router.get('/api/v1/finance/recurring/{pattern_id}/transactions')
def recurring_transactions(pattern_id:str,page:int=0,preview:bool=False):
    pid=uid(pattern_id)
    if not 0<=page<=10000:raise HTTPException(422,'invalid_page')
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SELECT id FROM finance.finance_recurring_detections WHERE pattern_id=%s ORDER BY sequence_no DESC LIMIT 1',(pid,))
        detection=cur.fetchone()
        if not detection:raise HTTPException(404,'pattern_not_found')
        from core.finance.recurring import review_members,preview_ids
        members,snapshot=review_members(cur,pid)
        ordered=members if preview else sorted(members,key=lambda r:(-r['booking_date'].toordinal(),str(r['id'])))
        ids=preview_ids(members) if preview else [str(r['id']) for r in ordered[page*50:(page+1)*50]]
        cur.execute('SELECT t.* FROM finance.v_transactions t WHERE t.id=ANY(%s::uuid[]) ORDER BY t.booking_date '+('ASC' if preview else 'DESC')+',t.id',(ids,))
        rows=cur.fetchall()
        signatures={(r['category_code'],r['subcategory_code'],r['transaction_type']) for r in members}
        common=dict(zip(('category_code','subcategory_code','transaction_type'),next(iter(signatures)))) if len(signatures)==1 else None
    return {'detection_id':str(detection['id']),'transactions':[transaction(r) for r in rows],
        'has_more':not preview and len(members)>(page+1)*50,'page':page,'preview':preview,
        'total':len(members),'protected_count':sum(bool(r['confirmed']) for r in members),
        'date_from':members[0]['booking_date'].isoformat() if members else None,
        'date_to':members[-1]['booking_date'].isoformat() if members else None,
        'snapshot':snapshot,'classification':common}


@router.post('/api/v1/finance/recurring/{pattern_id}/link')
def link_recurring(pattern_id:str,payload:dict=Body(...)):
    pid=uid(pattern_id);key=uid(payload.get('key'))
    parent=uid(payload['parent_id']) if payload.get('parent_id') else None
    previous=uid(payload['previous']) if payload.get('previous') else None
    digest=fingerprint('recurring-link-v1',[pid,parent,previous])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-recurring-link'))")
        if replay(cur,'finance_recurring_links',key,digest):return {'status':'saved'}
        cur.execute('SELECT p.*,g.root_id,g.link_id FROM finance.finance_recurring_patterns p JOIN finance.v_recurring_membership g ON g.pattern_id=p.id WHERE p.id=%s',(pid,))
        source=cur.fetchone()
        if not source:raise HTTPException(404,'pattern_not_found')
        if (str(source['link_id']) if source['link_id'] else None)!=previous:raise HTTPException(409,'review_changed')
        if parent:
            cur.execute('SELECT p.*,g.root_id FROM finance.finance_recurring_patterns p JOIN finance.v_recurring_membership g ON g.pattern_id=p.id WHERE p.id=%s',(parent,))
            target=cur.fetchone()
            cur.execute('SELECT 1 FROM finance.v_recurring_membership WHERE root_id=%s AND pattern_id<>%s LIMIT 1',(pid,pid))
            children=cur.fetchone()
            if not target or parent==pid or str(target['root_id'])!=parent or children or any(source[k]!=target[k] for k in ('account_id','direction','currency')):
                raise HTTPException(422,'invalid_recurring_link')
            cur.execute("SELECT pattern_id,cadence FROM finance.finance_recurring_detections WHERE id IN (SELECT DISTINCT ON(pattern_id) id FROM finance.finance_recurring_detections WHERE pattern_id IN (%s,%s) ORDER BY pattern_id,sequence_no DESC)",(pid,parent))
            cadence=cur.fetchall()
            if len(cadence)!=2 or any(r['cadence'] not in ('monthly','quarterly','yearly') for r in cadence):raise HTTPException(422,'invalid_recurring_link')
        cur.execute('INSERT INTO finance.finance_recurring_links(pattern_id,parent_id,previous,idempotency_key,payload_digest) VALUES (%s,%s,%s,%s,%s)',(pid,parent,previous,key,digest))
    return {'status':'saved'}


@router.post('/api/v1/finance/recurring/{pattern_id}/classify')
def classify_recurring_selection(pattern_id:str,payload:dict=Body(...)):
    from core.finance.recurring import member_ids_sql
    pid=uid(pattern_id);batch_key=uuid.UUID(uid(payload.get('key')))
    items=payload.get('items')
    if not isinstance(items,list) or not 1<=len(items)<=50 or any(not isinstance(i,dict) for i in items):raise HTTPException(422,'invalid_selection')
    selected=sorted([(uid(i.get('id')),uid(i['previous']) if i.get('previous') else None) for i in items])
    if len({tid for tid,_ in selected})!=len(selected):raise HTTPException(422,'invalid_selection')
    category=payload.get('category');subcategory=payload.get('subcategory') or None;kind=payload.get('transaction_type')
    overwrite=payload.get('overwrite') is True
    if not isinstance(category,str) or not category or (subcategory is not None and not isinstance(subcategory,str)) or not isinstance(kind,str):raise HTTPException(422,'invalid_classification')
    digest=fingerprint('recurring-classification-v1',[pid,selected,category,subcategory,kind,overwrite])
    keys=[str(uuid.uuid5(batch_key,str(i))) for i in range(len(selected))]
    with connection() as conn,conn.cursor() as cur:
        # Same lock order for every writer: membership, then existing classifier lock.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-recurring-link'))")
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        done=[replay(cur,'finance_review_events',key,digest) for key in keys]
        if all(done):return {'status':'saved','count':len(selected)}
        if any(done):raise HTTPException(409,'idempotency_conflict')
        validate_category(cur,category,subcategory)
        cur.execute('SELECT 1 FROM finance.finance_transaction_types WHERE code=%s',(kind,))
        if not cur.fetchone():raise HTTPException(422,'invalid_classification')
        cur.execute('SELECT t.id,t.review_id,t.confirmed,t.merchant_id FROM finance.v_transactions t WHERE t.id=ANY(%s::uuid[]) AND t.id IN ('+member_ids_sql()+')',([tid for tid,_ in selected],pid))
        rows={str(r['id']):r for r in cur.fetchall()}
        for tid,expected in selected:
            row=rows.get(tid)
            if row is None or (str(row['review_id']) if row['review_id'] else None)!=expected:raise HTTPException(409,'review_changed')
            if row['confirmed'] and not overwrite:raise HTTPException(409,'manual_review_protected')
        for (tid,_),key in zip(selected,keys):
            insert_manual(cur,tid,category,subcategory,kind,rows[tid]['merchant_id'],key,digest)
    return {'status':'saved','count':len(selected)}


@router.post('/api/v1/finance/recurring/{pattern_id}/approve')
def approve_recurring(pattern_id:str,payload:dict=Body(...)):
    from core.finance.recurring import review_members
    pid=uid(pattern_id);key=uid(payload.get('key'));did=uid(payload.get('detection_id'))
    previous=uid(payload['previous']) if payload.get('previous') else None
    kind=payload.get('recurring_type');snapshot=payload.get('snapshot')
    if kind not in ('subscription','fixed_cost','periodic_transfer','other_recurring') or not isinstance(snapshot,str) or len(snapshot)!=64:raise HTTPException(422,'invalid_recurring_review')
    classification=payload.get('classification')
    selected=[];category=subcategory=transaction_type=None;overwrite=False;scope='none'
    if classification is not None:
        if not isinstance(classification,dict):raise HTTPException(422,'invalid_classification')
        scope=classification.get('scope');overwrite=classification.get('overwrite') is True
        category=classification.get('category');subcategory=classification.get('subcategory') or None;transaction_type=classification.get('transaction_type')
        if scope not in ('selected','all') or not isinstance(category,str) or not category or not isinstance(transaction_type,str) or (subcategory is not None and not isinstance(subcategory,str)):raise HTTPException(422,'invalid_classification')
        if scope=='selected':
            items=classification.get('items')
            if not isinstance(items,list) or not 1<=len(items)<=50 or any(not isinstance(i,dict) for i in items):raise HTTPException(422,'invalid_selection')
            selected=sorted((uid(i.get('id')),uid(i['previous']) if i.get('previous') else None) for i in items)
            if len({t for t,_ in selected})!=len(selected):raise HTTPException(422,'invalid_selection')
        elif classification.get('items'):raise HTTPException(422,'invalid_selection')
    digest=fingerprint('recurring-approval-v1',[pid,did,previous,kind,snapshot,scope,category,subcategory,transaction_type,overwrite,selected])
    with connection() as conn,conn.cursor() as cur:
        for name in ('finance-recurring-link','finance-category-learning','finance-recurring-review'):
            cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(name,))
        cur.execute('SELECT pg_advisory_xact_lock(%s)',(IMPORT_LOCK,))
        if replay(cur,'finance_recurring_reviews',key,digest):return {'status':'saved','replayed':True}
        members,current_snapshot=review_members(cur,pid)
        if current_snapshot!=snapshot:raise HTTPException(409,'recurring_snapshot_changed')
        cur.execute('SELECT id FROM finance.finance_recurring_detections WHERE pattern_id=%s ORDER BY sequence_no DESC LIMIT 1',(pid,))
        detection=cur.fetchone()
        if not detection:raise HTTPException(404,'pattern_not_found')
        if str(detection['id'])!=did:raise HTTPException(409,'review_changed')
        cur.execute('SELECT root_id FROM finance.v_recurring_membership WHERE pattern_id=%s',(pid,))
        if str(cur.fetchone()['root_id'])!=pid:raise HTTPException(409,'review_changed')
        cur.execute('SELECT id FROM finance.finance_recurring_reviews WHERE pattern_id=%s ORDER BY sequence_no DESC LIMIT 1',(pid,))
        latest=cur.fetchone()
        if (str(latest['id']) if latest else None)!=previous:raise HTTPException(409,'review_changed')
        rows={str(r['id']):r for r in members}
        targets=[]
        if scope!='none':
            validate_category(cur,category,subcategory)
            cur.execute('SELECT 1 FROM finance.finance_transaction_types WHERE code=%s',(transaction_type,))
            if not cur.fetchone():raise HTTPException(422,'invalid_classification')
            if scope=='all':
                targets=[r for r in members if overwrite or not r['confirmed']]
            else:
                for tid,expected in selected:
                    row=rows.get(tid)
                    if row is None or (str(row['review_id']) if row['review_id'] else None)!=expected:raise HTTPException(409,'review_changed')
                    if row['confirmed'] and not overwrite:raise HTTPException(409,'manual_review_protected')
                    targets.append(row)
            insert_manual_batch(cur,[(str(row['id']),category,subcategory,transaction_type,row['merchant_id'],
                str(uuid.uuid5(uuid.UUID(key),'classification:'+str(row['id']))),digest) for row in targets])
        cur.execute("""INSERT INTO finance.finance_recurring_reviews
            (pattern_id,detection_id,status,recurring_type,previous,idempotency_key,payload_digest)
            VALUES (%s,%s,'confirmed',%s,%s,%s,%s)""",(pid,did,kind,previous,key,digest))
    return {'status':'saved','count':len(targets),'protected_count':sum(bool(r['confirmed']) for r in members) if not overwrite else 0}


@router.post('/api/v1/finance/recurring/{pattern_id}/review')
def review_recurring(pattern_id:str,payload:dict=Body(...)):
    pid=uid(pattern_id);key=uid(payload.get('key'));did=uid(payload.get('detection_id'))
    previous=uid(payload['previous']) if payload.get('previous') else None
    status=payload.get('status');kind=payload.get('recurring_type')
    if status not in ('confirmed','rejected','inactive','proposed') or kind not in ('subscription','fixed_cost','periodic_transfer','other_recurring'):
        raise HTTPException(422,'invalid_recurring_review')
    digest=fingerprint('recurring-review-v1',[pid,did,previous,status,kind])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-recurring-review'))")
        if replay(cur,'finance_recurring_reviews',key,digest):return {'status':'saved'}
        cur.execute('SELECT id FROM finance.finance_recurring_detections WHERE pattern_id=%s ORDER BY sequence_no DESC LIMIT 1',(pid,))
        row=cur.fetchone()
        if not row:raise HTTPException(404,'pattern_not_found')
        if str(row['id'])!=did:raise HTTPException(409,'review_changed')
        cur.execute('SELECT id FROM finance.finance_recurring_reviews WHERE pattern_id=%s ORDER BY sequence_no DESC LIMIT 1',(pid,))
        row=cur.fetchone()
        if (str(row['id']) if row else None)!=previous:raise HTTPException(409,'review_changed')
        cur.execute("""INSERT INTO finance.finance_recurring_reviews
            (pattern_id,detection_id,status,recurring_type,previous,idempotency_key,payload_digest)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",(pid,did,status,kind,previous,key,digest))
    return {'status':'saved'}


@router.post('/api/v1/finance/categorization')
def request_categorization():
    from core.finance.local_classification import settings
    with connection() as conn,conn.cursor() as cur:
        from core.finance.classification_settings import llm_enabled
        if llm_enabled(cur):
            try:settings()
            except ValueError:raise HTTPException(422,'finance_local_endpoint_required') from None
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-job-enqueue'))")
        cur.execute("SELECT id,job_kind FROM finance.finance_ingest_jobs WHERE status IN ('pending','running')")
        active=cur.fetchone()
        if active:
            if active['job_kind']!='categorize':raise HTTPException(409,'finance_job_busy')
            return {'job_id':str(active['id']),'status':'pending'}
        job=enqueue(cur,'categorize')
        cur.execute('''INSERT INTO finance.finance_categorization_targets(job_id,transaction_id)
            SELECT %s,id FROM finance.v_transactions WHERE NOT confirmed AND
            (category_code IS NULL OR (subcategory_code IS NULL AND classification_source IN ('RULE','MERCHANT','AI'))
             OR EXISTS(SELECT 1 FROM (SELECT DISTINCT ON(rule_id) active FROM finance.finance_recognition_rule_events ORDER BY rule_id,sequence_no DESC) r WHERE active))''', (job,))
    return {'job_id':job,'status':'pending'}


@router.post('/api/v1/finance/classification-settings')
def update_classification_settings(body:dict=Body(...)):
    value=body.get('llm_enabled')
    if type(value) is not bool:raise HTTPException(422,'finance_invalid_llm_setting')
    if value:
        from core.finance.local_classification import settings
        try:settings()
        except ValueError:raise HTTPException(422,'finance_local_endpoint_required') from None
    from core.finance.classification_settings import lock,llm_enabled
    with connection() as conn,conn.cursor() as cur:
        lock(cur)
        if llm_enabled(cur)!=value:
            cur.execute('INSERT INTO finance.finance_classification_settings_events(llm_enabled) VALUES (%s)',(value,))
    return {'llm_enabled':value}


@router.post('/api/v1/finance/categorization/{job_id}/stop')
def stop_categorization(job_id:str):
    with connection(worker=True) as conn,conn.cursor() as cur:
        cur.execute("UPDATE finance.finance_ingest_jobs SET status='failed',error_code='cancelled',finished_at=now() WHERE id=%s AND job_kind='categorize' AND status IN ('pending','running')",(uid(job_id),))
    return {'status':'stopped'}


@router.get('/api/v1/finance/categorization-results')
def categorization_results(job:str='',page:int=0,source:str=''):
    """Owner-only historical outcomes paired with current, editable transactions."""
    if not 0<=page<=100000 or source not in ('','core','llm'):raise HTTPException(422,'invalid_result_filter')
    job=uid(job) if job else ''
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        cur.execute("SELECT id,requested_at,finished_at,status FROM finance.finance_ingest_jobs WHERE job_kind='categorize' ORDER BY requested_at DESC,id DESC LIMIT 50")
        jobs=[serial(r) for r in cur.fetchall()]
        job=job or (jobs[0]['id'] if jobs else '')
        if not job:return {'jobs':jobs,'job':None,'items':[],'total':0,'page':page,'page_size':50}
        cur.execute("SELECT id,requested_at,finished_at,status FROM finance.finance_ingest_jobs WHERE id=%s AND job_kind='categorize'",(job,))
        selected=cur.fetchone()
        if not selected:raise HTTPException(404,'categorization_not_found')
        predicate="r.job_id=%s AND r.status='classified' AND e.actor='finance-local'"
        if source=='core':predicate+=" AND e.classification_source IN ('RULE','MERCHANT')"
        elif source=='llm':predicate+=" AND e.classification_source='AI'"
        cur.execute('SELECT count(*) AS n FROM finance.finance_categorization_results r JOIN finance.finance_review_events e ON e.id=r.review_id WHERE '+predicate,(job,))
        total=cur.fetchone()['n']
        cur.execute('''SELECT t.*,row_to_json(v) AS current,row_to_json(e) AS outcome,
            row_to_json(p) AS previous,r.created_at AS processed_at
            FROM finance.finance_categorization_results r
            JOIN finance.finance_review_events e ON e.id=r.review_id
            JOIN finance.finance_transactions t ON t.id=r.transaction_id
            LEFT JOIN finance.v_transactions v ON v.id=t.id
            LEFT JOIN finance.finance_review_events p ON p.id=e.supersedes_event_id
            WHERE '''+predicate+''' ORDER BY e.sequence_no DESC LIMIT 50 OFFSET %s''',(job,page*50))
        rows=cur.fetchall()
        accounts=managed_accounts(cur);groups=wealth_groups(cur);scope=transfer_scope(cur)
        cur.execute('SELECT code,name FROM finance.finance_categories')
        names={r['code']:r['name'] for r in cur.fetchall()}
        def label(event):
            return ' / '.join(names.get(event.get(k),event.get(k)) for k in ('category_code','subcategory_code') if event.get(k)) or 'Zonder categorie'
        from core.finance.local_rules import LABELS
        from core.finance.own_transfers import display as transfer_display
        items=[]
        for row in rows:
            current=row['current'];outcome=row['outcome'];previous=row['previous'] or {}
            live={k:v for k,v in row.items() if k not in ('current','outcome','previous','processed_at')}
            for key in ('review_id','confirmed','category_code','subcategory_code','transaction_type','merchant_id','merchant_data','confidence','classification_source','model_version','rule_version'):
                live[key]=current.get(key) if current else None
            item=transaction(live)
            item.update(transfer_display(live,item,scope,accounts,groups))
            item['account_label']=next((a['label'] for a in accounts if a['id']==str(row['account_id'])),'Rekening')
            kind='new' if not previous.get('category_code') else 'refined' if previous.get('category_code')==outcome['category_code'] and not previous.get('subcategory_code') and outcome.get('subcategory_code') else 'changed'
            source_name={'RULE':'CORE-regel','MERCHANT':'Jouw voorbeeld','AI':'Lokale LLM'}.get(outcome['classification_source'],'Automatisch')
            reason=LABELS.get((outcome.get('model_version') or '').removeprefix('finance-local-v1:core-rule-v1:'))
            reason=reason or ('Jouw bevestigde inkomenspatroon' if outcome.get('suggestion_method')=='income-pattern-v1' else 'Jouw beoordeling van een soortgelijke betaling' if outcome['classification_source']=='MERCHANT' else 'Beoordeling door je lokale LLM' if outcome['classification_source']=='AI' else 'Lokale herkenningsregel')
            item['result']={'before':label(previous),'assigned':label(outcome),'current':label(current or {}),
                'kind':kind,'source':source_name,'reason':reason,'processed_at':str(row['processed_at']),
                'review_id':outcome['id'],'source_review_id':outcome.get('source_review_id'),
                'state':'inactive' if not current else 'current' if current['review_id']==outcome['id'] else 'reviewed' if current['confirmed'] else 'changed'}
            items.append(item)
        return {'jobs':jobs,'job':serial(selected),'items':items,'total':total,'page':page,'page_size':50}


@router.post('/api/v1/finance/balances/refresh')
def request_balance_refresh():
    with connection(worker=False) as conn, conn.cursor() as cur:
        job=enqueue(cur,'balances')
    return {'job_id':job,'status':'pending'}


@router.post('/api/v1/finance/duplicates/reconcile')
def request_duplicate_reconciliation():
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-job-enqueue'))")
        cur.execute("SELECT job_kind FROM finance.finance_ingest_jobs WHERE status IN ('pending','running')")
        active=cur.fetchone()
        if active and active['job_kind']!='references':raise HTTPException(409,'finance_job_busy')
        job=enqueue(cur,'references')
    return {'job_id':job,'status':'pending'}


@router.get('/api/v1/finance/transactions/{transaction_id}/sources')
def sources(transaction_id:str):
    with connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT s.id AS source_id,s.file_id,b.id AS batch_id,b.status,r.locator
            FROM finance.finance_transaction_sources link JOIN finance.finance_import_records r ON r.id=link.record_id
            JOIN finance.v_import_status b ON b.id=r.batch_id JOIN finance.finance_source_documents s ON s.id=b.source_id
            WHERE link.transaction_id=%s ORDER BY b.created_at''',(uid(transaction_id),))
        return {'sources':[serial(r) for r in cur.fetchall()]}


@router.get('/api/v1/finance/sources/{source_id}')
def original(source_id:str):
    with connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT original_ciphertext FROM finance.finance_source_documents WHERE id=%s',(uid(source_id),))
        row=cur.fetchone()
        if not row: raise HTTPException(404,'source_not_found')
    # Exact original bytes, authenticated encrypted snapshot; never remote fetch.
    return Response(base64.b64decode(decrypt(row['original_ciphertext'])['bytes']),media_type='application/xml',
        headers={'Content-Disposition':'attachment; filename="core-finance-source.xml"'})


def replay(cur,table,key,digest):
    # Table name is only supplied as a fixed literal by internal callers.
    cur.execute(f'SELECT payload_digest FROM finance.{table} WHERE idempotency_key=%s',(uid(key),))
    row=cur.fetchone()
    if row and row['payload_digest']!=digest: raise HTTPException(409,'idempotency_conflict')
    return row is not None


@router.get('/api/v1/finance/account-management')
def account_management():
    with connection() as conn,conn.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        return {'accounts':managed_accounts(cur),'groups':wealth_groups(cur),'relationships':RELATIONSHIPS}


@router.post('/api/v1/finance/wealth-groups')
def create_wealth_group(payload:dict=Body(...)):
    key=uid(payload.get('key'))
    try:name=group_name(payload.get('name'))
    except ValueError:raise HTTPException(422,'invalid_group_name') from None
    digest=fingerprint('wealth-group-create-v1',[name])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        if replay(cur,'finance_wealth_group_events',key,digest):
            cur.execute('SELECT group_id FROM finance.finance_wealth_group_events WHERE idempotency_key=%s',(key,))
            return {'status':'saved','group_id':str(cur.fetchone()['group_id'])}
        cur.execute('INSERT INTO finance.finance_wealth_groups DEFAULT VALUES RETURNING id')
        gid=cur.fetchone()['id']
        cur.execute("""INSERT INTO finance.finance_wealth_group_events(group_id,private_data,actor,idempotency_key,payload_digest)
            VALUES (%s,%s,'owner',%s,%s)""",(gid,encrypt({'name':name}),key,digest))
    return {'status':'saved','group_id':str(gid)}


@router.post('/api/v1/finance/wealth-groups/{group_id}/name')
def rename_wealth_group(group_id:str,payload:dict=Body(...)):
    gid=uid(group_id);key=uid(payload.get('key'));expected=uid(payload.get('previous'))
    try:name=group_name(payload.get('name'))
    except ValueError:raise HTTPException(422,'invalid_group_name') from None
    digest=fingerprint('wealth-group-name-v1',[gid,name,expected])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        if replay(cur,'finance_wealth_group_events',key,digest):return {'status':'saved'}
        cur.execute('SELECT id FROM finance.finance_wealth_group_events WHERE group_id=%s ORDER BY sequence_no DESC LIMIT 1',(gid,))
        row=cur.fetchone()
        if not row:raise HTTPException(404,'group_not_found')
        if str(row['id'])!=expected:raise HTTPException(409,'group_changed')
        cur.execute("""INSERT INTO finance.finance_wealth_group_events(group_id,private_data,supersedes_event_id,actor,idempotency_key,payload_digest)
            VALUES (%s,%s,%s,'owner',%s,%s)""",(gid,encrypt({'name':name}),expected,key,digest))
    return {'status':'saved'}


@router.post('/api/v1/finance/accounts/{account_id}/management')
def save_account_management(account_id:str,payload:dict=Body(...)):
    aid=uid(account_id);key=uid(payload.get('key'))
    gid=uid(payload['group_id']) if payload.get('group_id') else None
    relation=payload.get('relationship','UNASSIGNED')
    expected=uid(payload['previous']) if payload.get('previous') else None
    expected_name=uid(payload['previous_name']) if payload.get('previous_name') else None
    try:name=normalize_name(payload.get('name'))
    except ValueError:raise HTTPException(422,'invalid_account_name') from None
    if not isinstance(relation,str) or relation not in RELATIONSHIPS or (gid is None)!=(relation=='UNASSIGNED'):
        raise HTTPException(422,'invalid_relationship')
    digest=fingerprint('account-management-v1',[aid,gid,relation,name,expected,expected_name])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        if replay(cur,'finance_account_group_events',key,digest):return {'status':'saved'}
        # Share the existing name writer's locks; a name/group edit commits together.
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('finance-account-name-key:'+key,))
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('finance-account-name:'+aid,))
        account=next((a for a in managed_accounts(cur) if a['id']==aid),None)
        if not account:raise HTTPException(404,'account_not_found')
        if account['group_event_id']!=expected or account['name_event_id']!=expected_name:
            raise HTTPException(409,'account_management_changed')
        if gid:
            cur.execute('SELECT 1 FROM finance.finance_wealth_groups WHERE id=%s',(gid,))
            if not cur.fetchone():raise HTTPException(422,'group_not_found')
        name_event=expected_name
        if name!=account['display_name']:
            if replay(cur,'finance_account_name_events',key,digest):raise HTTPException(409,'idempotency_conflict')
            cur.execute("""INSERT INTO finance.finance_account_name_events(account_id,private_data,supersedes_event_id,actor,idempotency_key,payload_digest)
                VALUES (%s,%s,%s,'owner',%s,%s) RETURNING id""",(aid,encrypt({'display_name':name}),expected_name,key,digest))
            name_event=cur.fetchone()['id']
        cur.execute("""INSERT INTO finance.finance_account_group_events(account_id,group_id,relationship,name_event_id,supersedes_event_id,actor,idempotency_key,payload_digest)
            VALUES (%s,%s,%s,%s,%s,'owner',%s,%s)""",(aid,gid,relation,name_event,expected,key,digest))
    return {'status':'saved'}


@router.get('/api/v1/finance/accounts/{account_id}/management-history')
def account_management_history(account_id:str):
    with connection() as conn,conn.cursor() as cur:
        cur.execute("""SELECT e.*,n.private_data AS name_data FROM finance.finance_account_group_events e
            LEFT JOIN finance.finance_account_name_events n ON n.id=e.name_event_id
            WHERE e.account_id=%s ORDER BY e.sequence_no DESC LIMIT 100""",(uid(account_id),))
        events=[]
        for r in cur.fetchall():
            item={k:v for k,v in serial(r).items() if k not in ('name_data','payload_digest','idempotency_key')}
            item['display_name']=decrypt(r['name_data'])['display_name'] if r['name_data'] else None
            events.append(item)
        return {'events':events}


@router.post('/api/v1/finance/accounts/{account_id}/name')
def rename_account(account_id:str,payload:dict=Body(...)):
    aid=uid(account_id); key=uid(payload.get('key'))
    expected=uid(payload['previous']) if payload.get('previous') else None
    try:
        name=normalize_name(payload.get('name'))
    except ValueError:
        raise HTTPException(422,'invalid_account_name') from None
    digest=fingerprint('account-name-review-v1',[aid,name,expected])
    with connection() as conn,conn.cursor() as cur:
        # Serialize retries, including accidental key reuse for another account.
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('finance-account-name-key:'+key,))
        if replay(cur,'finance_account_name_events',key,digest): return {'status':'saved'}
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('finance-account-name:'+aid,))
        cur.execute('SELECT 1 FROM finance.finance_accounts WHERE id=%s',(aid,))
        if not cur.fetchone(): raise HTTPException(404,'account_not_found')
        cur.execute("""SELECT id FROM finance.finance_account_name_events
            WHERE account_id=%s ORDER BY sequence_no DESC LIMIT 1""",(aid,))
        previous=cur.fetchone()
        if (str(previous['id']) if previous else None)!=expected:
            raise HTTPException(409,'account_name_changed')
        cur.execute("""INSERT INTO finance.finance_account_name_events
            (account_id,private_data,supersedes_event_id,actor,idempotency_key,payload_digest)
            VALUES (%s,%s,%s,'owner',%s,%s)""",
            (aid,encrypt({'display_name':name}),expected,key,digest))
    return {'status':'saved'}


@router.post('/api/v1/finance/transactions/{transaction_id}/category')
def categorize(transaction_id:str,payload:dict=Body(...)):
    tid=uid(transaction_id); key=uid(payload.get('key')); category=payload.get('category') or None
    expected=uid(payload['previous']) if payload.get('previous') else None
    digest=hashlib.sha256(canonical([tid,category,expected]).encode()).hexdigest()
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(tid,))
        if replay(cur,'finance_review_events',key,digest): return {'status':'saved'}
        cur.execute('SELECT * FROM finance.v_transactions WHERE id=%s',(tid,))
        row=cur.fetchone()
        if not row: raise HTTPException(404,'transaction_not_found')
        if (str(row['review_id']) if row['review_id'] else None)!=expected: raise HTTPException(409,'review_changed')
        validate_category(cur,category,None)
        cur.execute('''INSERT INTO finance.finance_review_events(transaction_id,category_code,supersedes_event_id,actor,idempotency_key,payload_digest,
            transaction_type,merchant_id,classification_source,confirmed)
            VALUES (%s,%s,%s,'owner',%s,%s,%s,%s,'MANUAL',true)''',
            (tid,category,predecessor(cur,tid),key,digest,row['transaction_type'],row['merchant_id']))
    return {'status':'saved'}


@router.post('/api/v1/finance/transactions/{transaction_id}/classification')
def classify(transaction_id:str,payload:dict=Body(...)):
    tid=uid(transaction_id);key=uid(payload.get('key'))
    expected=uid(payload['previous']) if payload.get('previous') else None
    category=payload.get('category') or None;subcategory=payload.get('subcategory') or None
    kind=payload.get('transaction_type','UNKNOWN');name=merchant_name(payload.get('merchant'))
    if not isinstance(kind,str) or any(v is not None and not isinstance(v,str) for v in (category,subcategory)):
        raise HTTPException(422,'invalid_classification')
    digest=fingerprint('classification-v1',[tid,kind,category,subcategory,name,expected])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        if replay(cur,'finance_review_events',key,digest): return {'status':'saved'}
        cur.execute('SELECT review_id FROM finance.v_transactions WHERE id=%s',(tid,))
        row=cur.fetchone()
        if not row: raise HTTPException(404,'transaction_not_found')
        if (str(row['review_id']) if row['review_id'] else None)!=expected: raise HTTPException(409,'review_changed')
        cur.execute('SELECT 1 FROM finance.finance_transaction_types WHERE code=%s',(kind,))
        if not cur.fetchone(): raise HTTPException(422,'invalid_classification')
        validate_category(cur,category,subcategory)
        merchant=merchant_id(cur,name)
        insert_manual(cur,tid,category,subcategory,kind,merchant,key,digest)
    return {'status':'saved'}


@router.get('/api/v1/finance/transactions/{transaction_id}/classifications')
def classification_history(transaction_id:str):
    with connection() as conn,conn.cursor() as cur:
        cur.execute("""SELECT r.*,m.private_data AS merchant_data,
            rule.private_data AS recognition_rule_data,rule.sequence_no AS recognition_version FROM finance.finance_review_events r
            LEFT JOIN finance.finance_counterparties m ON m.id=r.merchant_id
            LEFT JOIN finance.finance_recognition_rule_events rule ON rule.id=r.recognition_rule_event_id
            WHERE r.transaction_id=%s ORDER BY r.sequence_no DESC LIMIT 100""",(uid(transaction_id),))
        rows=[]
        for r in cur.fetchall():
            item={k:v for k,v in serial(r).items() if k not in ('merchant_data','recognition_rule_data','payload_digest','idempotency_key')}
            item['recognition_rule_name']=decrypt(r['recognition_rule_data'])['name'] if r.get('recognition_rule_data') else None
            item['merchant']=decrypt(r['merchant_data']).get('name') if r['merchant_data'] else None
            item['transaction_type']=r['transaction_type'] or 'UNKNOWN'
            item['classification_source']=r['classification_source'] or ('MERCHANT' if r['source_review_id'] else 'MANUAL')
            item['confirmed']=r['confirmed'] is not False
            item['confidence']=float(r['confidence']) if r['confidence'] is not None else None
            from core.finance.local_rules import LABELS
            version=r['model_version'] or ''
            item['local_rule']=LABELS.get(version.removeprefix('finance-local-v1:core-rule-v1:')) if version.startswith('finance-local-v1:core-rule-v1:') else None
            rows.append(item)
        return {'events':rows}


def category_suggestion_context(cur,seed_id):
    cur.execute("""SELECT t.*,r.source_review_id FROM finance.v_transactions t
        LEFT JOIN finance.finance_review_events r ON r.id=t.review_id WHERE t.id=%s""",(seed_id,))
    seed=cur.fetchone()
    if not seed or not seed['confirmed'] or seed['classification_source']!='MANUAL' or not seed['category_code'] or seed['source_review_id']:
        raise HTTPException(409,'suggestion_needs_manual_example')
    seed_payload=decrypt(seed['private_data']);scope=None;seed_group=None
    if seed['transaction_type']=='TRANSFER':
        scope=transfer_scope(cur);seed_group=internal_transfer_group(seed['account_id'],seed_payload,scope)
        if not seed_group:return seed,[],'transfer_group_required'
    identity=merchant_identity(seed_payload,seed['amount'],seed['currency'])
    if identity is None: return seed,[],'unsupported_pattern'
    cur.execute("""SELECT count(*) AS n FROM finance.v_transactions
        WHERE currency=%s AND (amount<0)=%s""",(seed['currency'],seed['amount']<0))
    if cur.fetchone()['n']>MAX_SCAN: raise HTTPException(422,'suggestion_scan_limit')
    cur.execute("""SELECT t.*,r.source_review_id FROM finance.v_transactions t
        LEFT JOIN finance.finance_review_events r ON r.id=t.review_id
        WHERE t.currency=%s AND (t.amount<0)=%s ORDER BY t.booking_date DESC,t.id""",
        (seed['currency'],seed['amount']<0))
    candidates=[]
    for row in cur.fetchall():
        payload=decrypt(row['private_data'])
        if scope is not None and internal_transfer_group(row['account_id'],payload,scope)!=seed_group:continue
        if merchant_identity(payload,row['amount'],row['currency'])!=identity: continue
        if row['confirmed'] and row['classification_source']=='MANUAL' and row['category_code'] and row['source_review_id'] is None and conflicts(row,seed):
            return seed,[],'conflicting_examples'
        if row['review_id'] is None and row['id']!=seed['id']: candidates.append(row)
    return seed,candidates,identity[0]


@router.get('/api/v1/finance/transactions/{transaction_id}/suggestions')
def category_suggestions(transaction_id:str):
    with connection() as conn,conn.cursor() as cur:
        requested_id=uid(transaction_id)
        cur.execute("""SELECT t.id,r.source_review_id FROM finance.v_transactions t
            LEFT JOIN finance.finance_review_events r ON r.id=t.review_id WHERE t.id=%s""",(requested_id,))
        selected=cur.fetchone();source_review=selected['source_review_id'] if selected else None
        seed_id=requested_id
        if source_review:
            cur.execute("""SELECT t.id FROM finance.finance_review_events r
                JOIN finance.v_transactions t ON t.id=r.transaction_id AND t.review_id=r.id
                WHERE r.id=%s AND r.source_review_id IS NULL""",(source_review,))
            original=cur.fetchone()
            if not original: raise HTTPException(409,'suggestion_example_changed')
            seed_id=str(original['id'])
        seed,rows,reason=category_suggestion_context(cur,seed_id)
        if source_review and str(seed['review_id'])!=str(source_review):
            raise HTTPException(409,'suggestion_example_changed')
        return {'seed_transaction_id':str(seed['id']),'seed_review_id':str(seed['review_id']),
            'category_code':seed['category_code'],'classification':{k:transaction(seed).get(k) for k in ('transaction_type','category_code','subcategory_code','merchant','classification_source','confidence')},'method':SUGGESTION_METHOD,'reason':reason,
            'from_original_example':bool(source_review),'total':len(rows),'transactions':[transaction(r) for r in rows[:50]]}


@router.post('/api/v1/finance/transactions/{transaction_id}/suggestion')
def accept_category_suggestion(transaction_id:str,payload:dict=Body(...)):
    tid=uid(transaction_id);seed_id=uid(payload.get('seed_transaction_id'))
    seed_review=uid(payload.get('seed_review_id'));key=uid(payload.get('key'))
    expected=uid(payload['previous']) if payload.get('previous') else None
    digest=fingerprint('category-suggestion-v1',[tid,seed_id,seed_review,expected,SUGGESTION_METHOD])
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        if replay(cur,'finance_review_events',key,digest): return {'status':'saved'}
        seed,rows,reason=category_suggestion_context(cur,seed_id)
        target=next((r for r in rows if str(r['id'])==tid),None)
        if str(seed['review_id'])!=seed_review or target is None:
            raise HTTPException(409,'suggestion_changed')
        if (str(target['review_id']) if target['review_id'] else None)!=expected:
            raise HTTPException(409,'suggestion_changed')
        insert_suggestion(cur,tid,seed,expected,key,digest,SUGGESTION_METHOD)
    return {'status':'saved'}


@router.post('/api/v1/finance/suggestions/approve')
def approve_category_selection(payload:dict=Body(...)):
    seed_id=uid(payload.get('seed_transaction_id'));seed_review=uid(payload.get('seed_review_id'))
    batch_key=uuid.UUID(uid(payload.get('key')))
    items=payload.get('items')
    if not isinstance(items,list) or not 1<=len(items)<=50 or any(not isinstance(i,dict) for i in items):
        raise HTTPException(422,'invalid_selection')
    selected=sorted([(uid(i.get('id')),uid(i['previous']) if i.get('previous') else None) for i in items],key=lambda item:item[0])
    if len({tid for tid,_ in selected})!=len(selected): raise HTTPException(422,'invalid_selection')
    digest=fingerprint('category-selection-v1',[seed_id,seed_review,selected,SUGGESTION_METHOD])
    keys=[str(uuid.uuid5(batch_key,str(i))) for i in range(len(selected))]
    with connection() as conn,conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('finance-category-learning'))")
        done=[replay(cur,'finance_review_events',key,digest) for key in keys]
        if all(done): return {'status':'saved','count':len(selected)}
        if any(done): raise HTTPException(409,'idempotency_conflict')
        seed,rows,_=category_suggestion_context(cur,seed_id)
        candidates={str(r['id']):r for r in rows}
        if str(seed['review_id'])!=seed_review: raise HTTPException(409,'suggestion_changed')
        for tid,expected in selected:
            target=candidates.get(tid)
            if target is None or (str(target['review_id']) if target['review_id'] else None)!=expected:
                raise HTTPException(409,'suggestion_changed')
        for (tid,expected),key in zip(selected,keys):
            insert_suggestion(cur,tid,seed,expected,key,digest,SUGGESTION_METHOD)
    return {'status':'saved','count':len(selected)}


@router.get('/api/v1/finance/unresolved')
def unresolved():
    with connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT r.* FROM finance.finance_import_records r JOIN finance.v_import_status b ON b.id=r.batch_id
            WHERE r.initial_outcome='unresolved' AND b.status IN ('partial','imported')
            AND NOT EXISTS(SELECT 1 FROM finance.finance_duplicate_events e WHERE e.record_id=r.id)
            ORDER BY r.created_at,r.id LIMIT 50''')
        records=cur.fetchall(); result=[]
        for r in records:
            cur.execute('SELECT identity_key,private_data FROM finance.finance_record_bank_references WHERE record_id=%s',(r['id'],))
            reference=cur.fetchone()
            identity=reference['identity_key'] if reference else None
            cur.execute('''WITH candidate_ids AS (
                SELECT id FROM finance.finance_transactions WHERE account_id=%s AND fingerprint=%s
                UNION SELECT s.transaction_id FROM finance.finance_record_bank_references x
                JOIN finance.finance_transaction_sources s ON s.record_id=x.record_id
                WHERE x.account_id=%s AND x.identity_key=%s)
                SELECT t.*,k.identity_key,k.private_data AS reference_data FROM candidate_ids c
                JOIN finance.v_transactions t ON t.id=c.id
                LEFT JOIN LATERAL (SELECT x.identity_key,x.private_data FROM finance.finance_transaction_sources s
                    JOIN finance.finance_record_bank_references x ON x.record_id=s.record_id
                    WHERE s.transaction_id=t.id ORDER BY x.created_at,x.record_id LIMIT 1) k ON true
                WHERE t.account_id=%s ORDER BY t.created_at,t.id LIMIT 50''',
                (r['account_id'],r['fingerprint'],r['account_id'],identity,r['account_id']))
            candidates=[]
            for candidate in cur.fetchall():
                candidate_identity=candidate.pop('identity_key')
                reference_data=candidate.pop('reference_data')
                candidates.append({**transaction(candidate),
                    'entry_reference':decrypt(reference_data)['entry_reference'] if reference_data else '',
                    'can_link':candidate['fingerprint']==r['fingerprint'] and not
                        (identity and candidate_identity and identity!=candidate_identity)})
            result.append({'id':str(r['id']),'locator':r['locator'],**decrypt(r['private_data']),
                'entry_reference':decrypt(reference['private_data'])['entry_reference'] if reference else '',
                'candidates':candidates})
    return {'records':result}


@router.post('/api/v1/finance/unresolved/{record_id}')
def resolve(record_id:str,payload:dict=Body(...)):
    rid=uid(record_id); key=uid(payload.get('key')); choice=payload.get('decision')
    tid=uid(payload['transaction_id']) if payload.get('transaction_id') else None
    if choice not in ('same','distinct') or (choice=='same' and not tid): raise HTTPException(422,'invalid_decision')
    digest=hashlib.sha256(canonical([rid,choice,tid]).encode()).hexdigest()
    with connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(%s)',(IMPORT_LOCK,))
        if replay(cur,'finance_duplicate_events',key,digest): return {'status':'saved'}
        cur.execute('''SELECT r.* FROM finance.finance_import_records r JOIN finance.v_import_status b ON b.id=r.batch_id
            WHERE r.id=%s AND r.initial_outcome='unresolved' AND b.status='partial'
            AND NOT EXISTS(SELECT 1 FROM finance.finance_duplicate_events e WHERE e.record_id=r.id)''',(rid,))
        record=cur.fetchone()
        if not record: raise HTTPException(409,'record_not_pending')
        if choice=='same':
            cur.execute('SELECT id FROM finance.v_transactions WHERE id=%s AND account_id=%s AND fingerprint=%s',
                (tid,record['account_id'],record['fingerprint']))
            if not cur.fetchone(): raise HTTPException(409,'candidate_changed')
            cur.execute('''SELECT 1 FROM finance.finance_record_bank_references own
                WHERE own.record_id=%s AND EXISTS(SELECT 1 FROM finance.finance_transaction_sources s
                    JOIN finance.finance_record_bank_references k ON k.record_id=s.record_id WHERE s.transaction_id=%s)
                AND NOT EXISTS(SELECT 1 FROM finance.finance_transaction_sources s
                    JOIN finance.finance_record_bank_references k ON k.record_id=s.record_id
                    WHERE s.transaction_id=%s AND k.identity_key=own.identity_key)''',(rid,tid,tid))
            if cur.fetchone():raise HTTPException(409,'bank_reference_differs')
            cur.execute('INSERT INTO finance.finance_transaction_sources(record_id,transaction_id) VALUES (%s,%s)',(rid,tid))
        else: tid=publish_record(cur,record,decrypt(record['private_data']))
        cur.execute('''INSERT INTO finance.finance_duplicate_events(record_id,transaction_id,decision,actor,idempotency_key,payload_digest)
            VALUES (%s,%s,%s,'owner',%s,%s)''',(rid,tid,choice,key,digest))
        cur.execute('''SELECT count(*) AS n FROM finance.finance_import_records r WHERE batch_id=%s AND initial_outcome='unresolved'
            AND NOT EXISTS(SELECT 1 FROM finance.finance_duplicate_events e WHERE e.record_id=r.id)''',(record['batch_id'],))
        remaining=cur.fetchone()['n']
        cur.execute('SELECT count(*) AS n FROM finance.finance_import_records WHERE batch_id=%s',(record['batch_id'],))
        count=cur.fetchone()['n']
        event(cur,record['batch_id'],'partial' if remaining else 'imported',count,remaining,actor='owner',key='review:'+key)
    return {'status':'saved'}


@router.post('/api/v1/finance/imports/{batch_id}/rollback')
def rollback(batch_id:str,payload:dict=Body(...)):
    bid=uid(batch_id)
    if payload.get('confirm') is not True: raise HTTPException(422,'confirmation_required')
    with connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(%s)',(IMPORT_LOCK,))
        cur.execute('SELECT * FROM finance.v_import_status WHERE id=%s',(bid,))
        row=cur.fetchone()
        if not row: raise HTTPException(404,'batch_not_found')
        if row['status']=='rolled_back': return {'status':'rolled_back'}
        if row['status'] not in ('partial','imported'): raise HTTPException(409,'batch_not_imported')
        event(cur,bid,'rolled_back',row['records'],row['unresolved'],actor='owner')
    return {'status':'rolled_back'}
