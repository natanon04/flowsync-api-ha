"""Authenticated business data. Hardware transport deliberately unavailable."""
import base64
import hashlib
import json
import math
import re
import logging
import io
import warnings
from PIL import Image, UnidentifiedImageError
import secrets
from decimal import Decimal
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID,uuid4
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from psycopg.types.json import Jsonb
from accounts import SignedIn, Admin, database, GoogleLogin, google_identity, token_hash
from settings import read_options
from policies import validate_work, METRICS

router=APIRouter(prefix='/api/v1',tags=['Household business'])
logger=logging.getLogger('uvicorn.error')
KINDS=Literal['work','inspection','batch','receipt','filter_change','calibration','repair','incident','report']
CHEMICALS={'alum','chlorine','soda'}
def finite_number(value):
    if type(value) not in (int,float):return False
    try:return math.isfinite(value)
    except OverflowError:return False

PROTECTED_EVIDENCE_FIELDS={'disputed','photo_group','evidence_exception','photos_deleted_at','photos_deleted_by','assigned_to','handover_checked_at','handover_checked_by','stop_verified','collection_started_by','collection_generation','calibration_approved','decision_by','decision_at','decision_reason','proposal','transferred_from','transferred_by','transferred_at','transfer_reason','conflict_archive','conflict_id','conflict_resolved_by','conflict_archive_id','discrepancy'}

class RecordInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    id:UUID
    kind:KINDS
    version:int=Field(0,ge=0)
    actual_at:datetime
    payload:dict
    reason:str|None=Field(None,max_length=2000)

class SettingInput(BaseModel):
    expected_version:UUID|None=None
    value:dict
    reauth_token:str

class ReauthInput(GoogleLogin): pass

@router.post('/auth/reauth')
def reauth(body:ReauthInput,user:SignedIn):
    client_id=read_options().get('google_client_id','')
    if not client_id: raise HTTPException(503,'Google authentication not configured')
    sub,email=google_identity(body.id_token,client_id,require_recent=True)
    with database() as db:
        row=db.execute('SELECT google_sub FROM flowsync_app.users WHERE id=%s',(user['id'],)).fetchone()
        if not row or row['google_sub']!=sub: raise HTTPException(403,'Use the same Google identity')
        reused=db.execute('SELECT 1 FROM flowsync_app.used_google_proofs WHERE proof_hash=%s',(token_hash(body.id_token),)).fetchone()
        if reused:raise HTTPException(403,'This Google proof was already used; sign in again')
        db.execute('INSERT INTO flowsync_app.used_google_proofs(proof_hash) VALUES(%s)',(token_hash(body.id_token),))
        token=secrets.token_urlsafe(32)
        db.execute("INSERT INTO flowsync_app.reauth VALUES(%s,%s,now()+interval '5 minutes')",(token_hash(token),user['id']))
    return {'reauth_token':token,'expires_in':300}

def require_reauth(db,user,token):
    row=db.execute('SELECT user_id FROM flowsync_app.reauth WHERE token_hash=%s AND user_id=%s AND expires_at>now()',(token_hash(token),user['id'])).fetchone()
    if not row: raise HTTPException(403,'Fresh Google re-authentication required')

def resource_conflict(db,resource):
    assigned_user_id=safe_payload_user_id_sql('assigned_to')
    row=db.execute('''SELECT l.work_id,COALESCE(a.email,c.email) AS holder
        FROM flowsync_app.resource_locks l JOIN flowsync_app.records r ON r.id=l.work_id
        JOIN flowsync_app.users c ON c.id=r.user_id
        LEFT JOIN flowsync_app.users a ON a.id='''+assigned_user_id+'''
        WHERE l.resource=%s''',(resource,)).fetchone()
    return HTTPException(409,{'code':'resource_locked','resource':resource,'work_id':str(row['work_id']) if row else None,'holder':row['holder'] if row else None})

def safe_payload_user_id_sql(field):
    """Build a guarded bigint expression for a known JSON user-ID field."""
    if field not in {'assigned_to','responsible_user_id'}:
        raise ValueError('Unexpected user ID field')
    value=f"r.payload->>'{field}'"
    normalized=f"NULLIF(ltrim({value},'0'),'')"
    return f"CASE WHEN {normalized} ~ '^[0-9]{{1,19}}$' AND (length({normalized})<19 OR {normalized}<='9223372036854775807') THEN {normalized}::bigint END"

def clean_payload(body,db,user,existing=None,existing_actual_at=None):
    p=dict(body.payload)
    requested_cancel=p.get('status')=='cancelled'
    if requested_cancel and (existing is None or not body.reason or not body.reason.strip()):raise HTTPException(422,'Cancellation requires an existing record and reason')
    if body.kind=='incident':raise HTTPException(403,'System incidents use dedicated reviewed lifecycle actions')
    if body.kind=='repair' and p.get('status') in {'completed','closed','repaired'}:raise HTTPException(403,'Repair completion requires administrator review and verified controller readiness')
    if body.actual_at.tzinfo is None: raise HTTPException(422,'Actual time must include timezone')
    if len(json.dumps(p))>12_000_000: raise HTTPException(413,'Draft exceeds 12MB upload limit; retain local copy')
    # Administrative evidence and handover proof can only originate in their reviewed endpoints.
    protected=PROTECTED_EVIDENCE_FIELDS
    old=existing or {}
    for key in protected:
        if key in p and p[key]!=old.get(key):raise HTTPException(403,'Administrative evidence fields require reviewed action')
        p.pop(key,None)
        if key in old:p[key]=old[key]
    photos=p.get('photos',[])
    if not isinstance(photos,list) or len(photos)>12 or any(not isinstance(photo,dict) for photo in photos):raise HTTPException(422,'Invalid photo list; maximum 12 photos')
    expanded=[]
    for photo in photos:
        if 'ref_index' in photo:
            index=photo['ref_index']
            if existing is None or type(index) is not int or index<0 or index>=len(old.get('photos',[])):raise HTTPException(422,'Photo reference requires the same existing record version')
            expanded.append(dict(old['photos'][index]))
        else:expanded.append(photo)
    p['photos']=expanded;photos=expanded
    if len(json.dumps(p))>12_000_000:raise HTTPException(413,'Record evidence exceeds upload limit')
    if existing is not None:
        previous={photo.get('bytes') for photo in old.get('photos',[])}
        retained={photo.get('bytes') for photo in p.get('photos',[])}
        if not previous.issubset(retained):raise HTTPException(403,'Confirmed photos require administrative deletion review')
    if body.kind=='calibration':
        if p.get('chemical') not in CHEMICALS:raise HTTPException(422,'Select a registered dosing pump')
        samples=p.get('samples',[])
        if not isinstance(samples,list) or len(samples)>100 or any(not isinstance(s,dict) for s in samples):raise HTTPException(422,'Invalid calibration sample list')
        for sample in samples:
            for key in ('duration_seconds','volume_ml'):
                value=sample.get(key)
                if not finite_number(value) or value<=0:raise HTTPException(422,'Calibration samples need finite positive measured values')
        if existing is not None and p.get('chemical')!=old.get('chemical'):raise HTTPException(422,'A calibration set cannot change pumps; create a new set')
        changed=existing is not None and (any(p.get(k)!=old.get(k) for k in ('samples','duration_seconds','volume_ml','interrupted')) or (existing_actual_at is not None and body.actual_at!=existing_actual_at))
        p['calibration_inputs_changed']=changed
        if existing is None or changed:
            p['status']='incomplete';p['rate_approved']=False;p['stop_verified']=None;p['collection_started_by']=None;p['collection_generation']=str(uuid4())
        else:
            p['status']=old.get('status','incomplete');p['rate_approved']=old.get('rate_approved',False)
        if old.get('interrupted') and not p.get('interrupted'):raise HTTPException(422,'Interrupted sets remain incomplete; create a new set')
    photos=p.get('photos',[])
    if not isinstance(photos,list) or len(photos)>12: raise HTTPException(422,'Maximum 12 photos per record')
    for photo in photos:
        if not isinstance(photo,dict) or photo.get('source') not in ('camera','library'): raise HTTPException(422,'Photo source required')
        try:
            raw=base64.b64decode(photo['bytes'],validate=True)
            if len(raw)>5_000_000: raise ValueError()
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw), formats=['JPEG','PNG','WEBP']) as image:
                    if image.width*image.height>25_000_000: raise ValueError()
                    image.verify()
            photo['sha256']=hashlib.sha256(raw).hexdigest()
        except (KeyError,ValueError,TypeError,OSError,UnidentifiedImageError,Image.DecompressionBombWarning,Image.DecompressionBombError): raise HTTPException(422,'Invalid photo or over 5MB; keep local evidence') from None
    p['evidence_count']=len(photos)
    if body.kind=='work':
        workflow=p.get('workflow')
        resources={'drain':['production'], 'manual_wash':['household_filters'], 'coarse_wash':['coarse_filter'], 'pp_replace':['pp'], 'media_replace':['household_filters'], 'uf_wash':['uf'], 'resin_regen':['resin']}
        if workflow not in resources: raise HTTPException(422,'Unknown workflow')
        if workflow=='media_replace' and existing is None:raise HTTPException(422,'Use the full-vessel media replacement record with its actual registered vessel')
        p['resources']=resources[workflow]
        if p.get('status','draft') not in {'draft','active','paused','awaiting_evidence','completed','cancelled'}:raise HTTPException(422,'Unknown work status')
        if workflow not in {'drain','uf_wash','resin_regen'} and p.get('status')=='completed' and p.get('normal_position_confirmed') is not True:raise HTTPException(422,'Confirm normal on-site position before completing work')
        if workflow=='manual_wash' and p.get('status')=='completed' and (len(p.get('vessels',[]))!=3 or not all(v is True for v in p['vessels'])):raise HTTPException(422,'All three vessels must be confirmed, or retain partial work')
        try: validate_work(p)
        except ValueError as e: raise HTTPException(422,str(e)) from None
        if workflow in {'drain','uf_wash','resin_regen'} and p.get('status') not in (None,'draft','paused'):raise HTTPException(423,'Hardware workflow not ready in this development scope')
        # There is no authorized hardware evidence ingestion in this build.
        if p.get('workflow')=='drain' and p.get('status')=='completed':
            raise HTTPException(423,'Drain completion awaits authorized controller/on-site confirmation flow')
    if body.kind in ('batch','receipt'):
        if p.get('chemical') not in CHEMICALS: raise HTTPException(422,'Unknown chemical')
        if body.kind=='batch' and p.get('full_batch') is not True: raise HTTPException(422,'Only full new batches are supported')
        if body.kind=='batch' and p['chemical'] in {'alum','chlorine'}:
            if p.get('solution_liters') not in (None,200):raise HTTPException(422,'The confirmed alum/chlorine full tank is 200 liters; partial refills are not supported')
        for name in ('ingredient_amount','solution_liters','amount'):
            v=p.get(name)
            if v is not None and (not finite_number(v) or v<=0): raise HTTPException(422,f'{name} must be positive or unknown')
        if body.kind=='receipt' and (p.get('amount') is None or not p.get('unit')): raise HTTPException(422,'Receipt amount and actual unit required')
        if p.get('ingredient_amount') is not None and not p.get('ingredient_unit'): raise HTTPException(422,'Ingredient unit required')
        for unit_key in ('ingredient_unit','unit'):
            if p.get(unit_key) is not None and p[unit_key] not in {'kg','g','L','mL'}:raise HTTPException(422,'Unsupported chemical unit')
        recipe=None
        if p.get('recipe_version'):
            try:version=UUID(str(p['recipe_version']))
            except ValueError:raise HTTPException(422,'Invalid recipe version') from None
            recipe=db.execute("SELECT value FROM flowsync_app.setting_versions WHERE key='recipes' AND id=%s",(version,)).fetchone()
        p['recipe_snapshot']=recipe['value'].get(p['chemical']) if recipe else None
        p['recipe_unverified']=recipe is None
        if body.kind=='batch':
            from policies import recipe_deviation
            p['recipe_deviation']=recipe_deviation(p,p['recipe_snapshot'])
        if recipe:p['links']=list(dict.fromkeys(p.get('links',[])+[str(p['recipe_version'])]))
        p['controller_readiness']='unconfirmed'
    if body.kind=='filter_change':
        from filter_rules import ASSETS
        if p.get('full_vessel') is not True:raise HTTPException(422,'Full vessel replacement confirmation required')
        if p.get('asset') not in {'glass','anthracite_manganese','carbon','resin'} and not (existing and old.get('asset')==p.get('asset') and p.get('asset') in ASSETS):raise HTTPException(422,'Media replacement is for a full media vessel; coarse washing and PP replacement have separate workflows')
    if body.kind=='report':
        if p.get('point') not in ('raw','tank2000','kitchen','basin') or not str(p.get('note','')).strip():raise HTTPException(422,'Abnormal water report needs a point and observations')
    if body.kind=='inspection':
        if p.get('point') not in ('raw','tank2000','kitchen','basin'): raise HTTPException(422,'Unknown inspection point')
        if p.get('round_id'):
            try:round_id=UUID(str(p['round_id']))
            except ValueError:raise HTTPException(422,'Invalid round ID') from None
            round=db.execute('SELECT required_points FROM flowsync_app.inspection_rounds WHERE id=%s',(round_id,)).fetchone()
            if not round or p['point'] not in round['required_points']:raise HTTPException(422,'Point does not belong to this round')
        measurements=p.get('measurements',{})
        if not isinstance(measurements,dict) or set(measurements)-METRICS: raise HTTPException(422,'Unexpected measurement')
        for metric,v in measurements.items():
            if not isinstance(v,dict) or not finite_number(v.get('value')): raise HTTPException(422,'Finite numeric value required')
        instrument=db.execute("SELECT value FROM flowsync_app.settings WHERE key='instrument'").fetchone()
        instrument=instrument['value'] if instrument else {}
        p['instrument_snapshot']=instrument
        # Freshness/time proof is not accepted from the client itself.
        p['instrument_ready']=False
        p['time_trusted']=False
        from inspections import measurement_proof
        measurement_proof(db,body,p,user)
        p['closure_eligible']=False
        p.pop('closed_incident_id',None)
        p.pop('closure_evaluated_at',None)
        p['complete']=set(measurements)==METRICS
        p['closure_reason']='ผลยังไม่ครบ 5 ค่า' if not p['complete'] else 'เวลาไม่ยืนยันจากบริการ ใช้ปิดเหตุไม่ได้' if not p['time_trusted'] else 'เครื่องไม่พร้อมหรือไม่ทราบ ณเวลาวัด ใช้ปิดเหตุไม่ได้' if not p['instrument_ready'] else 'พิจารณาความสด เกณฑ์ หน่วย และสภาพระบบปัจจุบันก่อนปิดเหตุ'
    if requested_cancel:p['status']='cancelled'
    return p

def movement(db,record_id,kind,p,cancelled=False):
    if cancelled:
        db.execute('DELETE FROM flowsync_app.stock_movements WHERE id=%s',(record_id,));return
    if kind=='receipt': amount,unit=p['amount'],p['unit']
    elif kind=='batch':
        amount=p.get('ingredient_amount');unit=p.get('ingredient_unit')
        if amount is None or not unit:
            db.execute('DELETE FROM flowsync_app.stock_movements WHERE id=%s',(record_id,));return
        amount=-amount
    else: return
    amount=Decimal(str(amount))
    if unit=='g':amount/=1000;unit='kg'
    elif unit=='mL':amount/=1000;unit='L'
    db.execute('''INSERT INTO flowsync_app.stock_movements(id,chemical,amount,unit) VALUES(%s,%s,%s,%s)
        ON CONFLICT(id) DO UPDATE SET chemical=excluded.chemical,amount=excluded.amount,unit=excluded.unit''',(record_id,p['chemical'],amount,unit))

def audit(db,user,record_id,action,before,after,reason=None):
    from evidence import sanitized
    before=sanitized(before)
    after=sanitized(after)
    db.execute('INSERT INTO flowsync_app.audit(actor_id,record_id,action,before_value,after_value,reason) VALUES(%s,%s,%s,%s,%s,%s)',
        (user['id'],record_id,action,Jsonb(before) if before else None,Jsonb(after),reason))

def fingerprint(body):
    return hashlib.sha256(json.dumps(body.model_dump(mode='json'),sort_keys=True,separators=(',',':')).encode()).hexdigest()

# The list carries evidence references; image bytes are fetched for one detail only.
RECORD_COLUMNS=f"""r.id,r.kind,r.user_id,r.version,r.actual_at,r.created_at,r.updated_at,r.cancelled,
 jsonb_set(r.payload,'{{photos}}',COALESCE((SELECT jsonb_agg((p.photo-'bytes')||jsonb_build_object('ref_index',p.ord-1)) FROM jsonb_array_elements(COALESCE(r.payload->'photos','[]'::jsonb)) WITH ORDINALITY AS p(photo,ord)),'[]'::jsonb)) AS payload,
 (SELECT email FROM flowsync_app.users WHERE id=CASE WHEN r.kind='incident' THEN {safe_payload_user_id_sql('responsible_user_id')} END) AS responsible_name"""

@router.get('/batch-reviews')
def batch_reviews(user:SignedIn,missing:Literal['ingredient','volume'],chemical:Literal['alum','chlorine','soda']|None=None,before_created_at:datetime|None=None,before_id:UUID|None=None,limit:int=Query(25,ge=1,le=50)):
    if (before_created_at is None)!=(before_id is None) or (before_created_at is not None and before_created_at.tzinfo is None):
        raise HTTPException(422,'Both cursor fields with a timezone are required')
    condition="((r.payload->>'ingredient_amount') IS NULL OR NULLIF(r.payload->>'ingredient_unit','') IS NULL)" if missing=='ingredient' else "(r.payload->>'solution_liters') IS NULL"
    query='SELECT '+RECORD_COLUMNS+",u.email AS actor FROM flowsync_app.records r JOIN flowsync_app.users u ON u.id=r.user_id WHERE r.kind='batch' AND NOT r.cancelled AND "+condition
    params=[]
    if chemical is not None:
        query+=" AND r.payload->>'chemical'=%s";params.append(chemical)
    if before_created_at is not None:
        query+=' AND (r.created_at,r.id)<(%s,%s)';params.extend((before_created_at,before_id))
    query+=' ORDER BY r.created_at DESC,r.id DESC LIMIT %s';params.append(limit+1)
    with database() as db:rows=db.execute(query,params).fetchall()
    page=rows[:limit]
    cursor={'created_at':page[-1]['created_at'],'id':page[-1]['id']} if len(rows)>limit and page else None
    return {'records':page,'next_cursor':cursor}

@router.get('/records')
def records(user:SignedIn,offset:int=Query(0,ge=0),limit:int=Query(25,ge=1,le=50)):
    with database() as db:
        rows=db.execute('SELECT '+RECORD_COLUMNS+',u.email AS actor FROM flowsync_app.records r JOIN flowsync_app.users u ON u.id=r.user_id ORDER BY r.created_at DESC,r.id DESC LIMIT %s OFFSET %s',(limit+1,offset)).fetchall()
    return {'records':rows[:limit],'limit':limit,'offset':offset,'truncated':len(rows)>limit}

@router.get('/records/{record_id}')
def record_detail(record_id:UUID,user:SignedIn):
    responsible_user_id=safe_payload_user_id_sql('responsible_user_id')
    with database() as db:row=db.execute("SELECT r.*,u.email AS actor,a.email AS responsible_name FROM flowsync_app.records r JOIN flowsync_app.users u ON u.id=r.user_id LEFT JOIN flowsync_app.users a ON a.id=CASE WHEN r.kind='incident' THEN "+responsible_user_id+" END WHERE r.id=%s",(record_id,)).fetchone()
    if not row:raise HTTPException(404,'Record not found')
    row.pop('request_hash');return row

@router.post('/records',status_code=201)
def create(body:RecordInput,user:SignedIn):
    digest=fingerprint(body)
    with database() as db:
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(str(body.id),))
        existing=db.execute('SELECT * FROM flowsync_app.records WHERE id=%s',(body.id,)).fetchone()
        if existing:
            if existing['user_id']!=user['id']: raise HTTPException(403,'Another owner')
            if existing['request_hash']!=digest: raise HTTPException(409,'Operation ID has different content')
            audit(db,user,body.id,'duplicate_received',None,{'operation_id':str(body.id),'version':existing['version']},'Idempotent retry; no new business event')
            existing.pop('request_hash');return existing
        p=clean_payload(body,db,user)
        if body.kind=='work':p['assigned_to']=user['id']
        row=db.execute('''INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash)
            VALUES(%s,%s,%s,%s,%s,%s) RETURNING *''',(body.id,body.kind,user['id'],Jsonb(p),body.actual_at,digest)).fetchone()
        if body.kind=='work' and p.get('status')=='active':
            for resource in sorted(p.get('resources',[])):
                locked=db.execute('INSERT INTO flowsync_app.resource_locks(resource,work_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING resource',(resource,body.id)).fetchone()
                if not locked: raise resource_conflict(db,resource)
        if p.get('status')=='cancelled':db.execute('UPDATE flowsync_app.records SET cancelled=true WHERE id=%s',(body.id,));row['cancelled']=True
        movement(db,body.id,body.kind,p,cancelled=p.get('status')=='cancelled')
        audit(db,user,body.id,'created',None,p)
        from inspections import record_inspection_triggers
        record_inspection_triggers(db,body.id,body.kind,p,user,1)
        if body.kind=='inspection' and p.get('status')!='cancelled':
            from inspections import process_inspection
            process_inspection(db,body.id,p,body.actual_at,user)
            row['payload']=p
        row.pop('request_hash');return row

@router.put('/records/{record_id}')
def update(record_id:UUID,body:RecordInput,user:SignedIn):
    if body.id!=record_id: raise HTTPException(422,'Record ID mismatch')
    if not body.reason or not body.reason.strip(): raise HTTPException(422,'Revision reason required')
    with database() as db:
        row=db.execute('SELECT * FROM flowsync_app.records WHERE id=%s FOR UPDATE',(record_id,)).fetchone()
        if not row: raise HTTPException(404,'Record not found')
        if row['payload'].get('conflict_archive'):raise HTTPException(403,'Conflict evidence is immutable; use reviewed evidence retention actions')
        if row['user_id']!=user['id'] and not (row['kind']=='work' and row['payload'].get('assigned_to')==user['id']): raise HTTPException(403,'Only owner or confirmed assignee may revise work')
        if row['version']!=body.version:
            if row['version']==body.version+1 and row['request_hash']==fingerprint(body):
                row.pop('request_hash');return row
            raise HTTPException(409,'Version conflict; preserve both drafts')
        if row['kind']!=body.kind: raise HTTPException(422,'Cannot change record kind')
        p=clean_payload(body,db,user,existing=row['payload'],existing_actual_at=row['actual_at'])
        if body.kind=='calibration' and (p.get('calibration_inputs_changed') or p.get('status')=='cancelled'):db.execute('UPDATE flowsync_app.calibration_rates SET suspended=true WHERE record_id=%s',(record_id,))
        if body.kind=='work':p['assigned_to']=row['payload'].get('assigned_to',row['user_id'])
        if body.kind=='work' and row['payload'].get('workflow')!=p.get('workflow'):raise HTTPException(422,'Cannot change workflow on an existing work order')
        if body.kind=='work' and p.get('status')=='active':
            for resource in p['resources']:
                holder=db.execute('SELECT work_id FROM flowsync_app.resource_locks WHERE resource=%s',(resource,)).fetchone()
                if holder and holder['work_id']!=record_id:raise resource_conflict(db,resource)
                acquired=db.execute('INSERT INTO flowsync_app.resource_locks(resource,work_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING work_id',(resource,record_id)).fetchone()
                if not acquired:
                    current=db.execute('SELECT work_id FROM flowsync_app.resource_locks WHERE resource=%s',(resource,)).fetchone()
                    if not current or current['work_id']!=record_id:raise resource_conflict(db,resource)
        if body.kind=='work' and p.get('status') in ('completed','cancelled') and p.get('normal_position_confirmed') is True and (p.get('evidence_count',0)>0 or p.get('evidence_exception')):
            db.execute('DELETE FROM flowsync_app.resource_locks WHERE work_id=%s',(record_id,))
        if body.kind=='inspection':
            from inspections import invalidate_changed_closure
            invalidate_changed_closure(db,row,p,body.actual_at,user,body.reason)
        if body.kind=='inspection' and p.get('status')!='cancelled':
            p['time_trusted']=False
            p['time_uncertain']=True
            from inspections import process_inspection
            process_inspection(db,record_id,p,body.actual_at,user)
        cancelled=p.get('status')=='cancelled'
        if cancelled and db.execute('SELECT 1 FROM flowsync_app.resource_locks WHERE work_id=%s',(record_id,)).fetchone():
            raise HTTPException(409,'Work still holds resources; verify normal position and required evidence before cancellation')
        movement(db,record_id,body.kind,p,cancelled)
        audit(db,user,record_id,'cancelled' if cancelled else 'revised',row['payload'],p,body.reason)
        if not (cancelled and row['cancelled']):
            recipients={row['user_id'],user['id']}
            recipients.update(r['id'] for r in db.execute("SELECT id FROM flowsync_app.users WHERE active AND role='admin'").fetchall())
            if row['payload'].get('assigned_to'):recipients.add(row['payload']['assigned_to'])
            for linked in db.execute("SELECT payload->'recipients' AS recipients FROM flowsync_app.records WHERE kind='incident' AND payload->'links' @> %s",(Jsonb([str(record_id)]),)).fetchall():
                recipients.update(linked['recipients'] or [])
            for recipient in recipients:
                db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,record_id,'record_cancelled' if cancelled else 'record_revised',Jsonb({'record_kind':body.kind,'actor_id':user['id'],'reason':body.reason,'stock_recomputed':body.kind in ('receipt','batch'),'device_commands_sent':False,'category':'chemicals' if body.kind in ('receipt','batch') else 'water' if body.kind in ('inspection','report') else 'filters' if body.kind in ('work','filter_change') else 'work'})))
        from inspections import record_inspection_triggers
        if any(p.get(k)!=row['payload'].get(k) for k in ('asset','full_vessel','status','evidence_count','point')):record_inspection_triggers(db,record_id,body.kind,p,user,row['version']+1)
        result=db.execute('UPDATE flowsync_app.records SET payload=%s,actual_at=%s,version=version+1,updated_at=now(),cancelled=%s,request_hash=%s WHERE id=%s RETURNING *',(Jsonb(p),body.actual_at,cancelled,fingerprint(body),record_id)).fetchone()
        result.pop('request_hash');return result

@router.get('/business-summary')
def summary(user:SignedIn):
    from concurrent.futures import ThreadPoolExecutor
    from pump_runtime import accumulate_runtime,estimate_batch
    with database() as db:
        from stock_notice import stock_snapshot
        stock,uncertain,stock_policy=stock_snapshot(db)
        missing_volume=db.execute("SELECT id,payload->>'chemical' AS chemical,actual_at FROM flowsync_app.records WHERE kind='batch' AND NOT cancelled AND payload->>'solution_liters' IS NULL ORDER BY actual_at DESC,id DESC LIMIT 201").fetchall()
        settings={r['key']:r['value'] for r in db.execute('SELECT key,value FROM flowsync_app.settings').fetchall()}
        if stock_policy or 'stock_policy' in settings:settings['stock_policy']=stock_policy
        assigned_user_id=safe_payload_user_id_sql('assigned_to')
        locks=db.execute('''SELECT l.resource,l.work_id,l.acquired_at,r.kind,r.payload->>'workflow' AS workflow,
            COALESCE(assignee.email,creator.email) AS holder,
            COALESCE(assignee.id,creator.id) AS holder_id
            FROM flowsync_app.resource_locks l JOIN flowsync_app.records r ON r.id=l.work_id
            JOIN flowsync_app.users creator ON creator.id=r.user_id
            LEFT JOIN flowsync_app.users assignee ON assignee.id='''+assigned_user_id).fetchall()
        from calibrations import rate_status
        rates=rate_status(db)
        latest_batches={}
        for chemical in CHEMICALS:
            row=db.execute("SELECT id,actual_at,payload FROM flowsync_app.records WHERE kind='batch' AND NOT cancelled AND payload->>'chemical'=%s ORDER BY actual_at DESC,id DESC LIMIT 1",(chemical,)).fetchone()
            if row:latest_batches[chemical]={**row['payload'],'id':str(row['id']),'actual_at':row['actual_at']}
        from filter_rules import registry,stock_alerts
        filters=registry(db)
        from schedules import due_work
        due=due_work(db,settings,filters)
        attention=db.execute("SELECT "+RECORD_COLUMNS+" FROM flowsync_app.records r WHERE NOT cancelled AND ((kind='incident' AND payload->>'status'='open' AND COALESCE(payload->>'type','') NOT IN ('filter_due','calibration_missing','stock_low')) OR (kind='work' AND COALESCE(payload->>'status','draft') NOT IN ('completed','cancelled'))) ORDER BY actual_at ASC LIMIT 200").fetchall()
        for item in attention:item.pop('request_hash',None)
    now=datetime.now(timezone.utc)
    bindings=settings.get('bindings',{}) if isinstance(settings.get('bindings',{}),dict) else {}
    pump_entities=[binding.get('entity_id') for chemical in CHEMICALS
        if isinstance((binding:=bindings.get(f'{chemical}_pump_running')),dict)
        and isinstance(binding.get('entity_id'),str) and binding.get('entity_id')]
    from main import ha_pump_history,ha_request
    eligible={};futures={}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for chemical in CHEMICALS:
            rate=rates[chemical];batch=latest_batches.get(chemical)
            if rate.get('status')!='ready':
                continue
            if not batch or batch.get('full_batch') is not True or batch.get('solution_liters') is None:
                rate.update(estimate_batch(rate,batch,None,now))
                continue
            try:
                batch_at=batch['actual_at'];rate_at=rate['effective_from']
                if batch_at.tzinfo is None or rate_at is None or batch_at<rate_at or batch_at>now:continue
            except (KeyError,AttributeError,TypeError):continue
            binding=bindings.get(f'{chemical}_pump_running')
            entity=binding.get('entity_id') if isinstance(binding,dict) else None
            if not isinstance(entity,str) or not re.fullmatch(r'binary_sensor\.[a-z0-9_]+',entity):
                rates[chemical].update(estimate_batch(rate,batch,{'status':'unknown','reason':'ยังไม่ผูก binary sensor เวลาทำงานของปั๊ม'},now))
                continue
            if pump_entities.count(entity)>1:
                rates[chemical].update(estimate_batch(rate,batch,{'status':'unknown','reason':'แหล่งเวลาปั๊มถูกผูกซ้ำกับสารอื่น โปรดตรวจการตั้งค่า'},now))
                continue
            eligible[chemical]=(batch,entity)
            futures[(chemical,'history')]=pool.submit(ha_pump_history,entity,batch_at,now)
            futures[(chemical,'current')]=pool.submit(ha_request,f'states/{entity}')
        for chemical,(batch,entity) in eligible.items():
            try:
                history=futures[(chemical,'history')].result()
                state=futures[(chemical,'current')].result()
                current=state.get('state') if isinstance(state,dict) and state.get('entity_id')==entity else None
                current_changed=state.get('last_changed') if isinstance(state,dict) and state.get('entity_id')==entity else None
                runtime=accumulate_runtime(history,batch['actual_at'],now,current,current_changed)
            except HTTPException as error:
                message='อ่านประวัติ/สถานะปั๊มจาก Home Assistant ไม่สำเร็จ'
                if error.status_code==503:message='Home Assistant ยังอ่านประวัติปั๊มไม่ได้'
                runtime={'status':'unknown','runtime_seconds':None,'reason':message}
            except Exception as error:
                logger.warning('Pump runtime history unavailable (%s)',type(error).__name__)
                runtime={'status':'unknown','runtime_seconds':None,'reason':'รูปแบบประวัติปั๊มอ่านไม่ได้'}
            batch['entity_id']=entity
            rates[chemical].update(estimate_batch(rates[chemical],batch,runtime,now))
    result={'calibration_rates':rates,'stock_alerts':stock_alerts(stock,stock_policy),'stock_uncertain_chemicals':uncertain,'batches_missing_volume':missing_volume[:200],'batches_missing_volume_truncated':len(missing_volume)>200,'attention':attention,'attention_limit':200,'due_work':due,'filters':filters,'stock':stock,'settings':settings,'locks':locks,'observed_at':now,'device_commands_enabled':False}
    if user['role']=='admin':
        from backups import backup_status
        result['backup']=backup_status(user)
    return result

@router.put('/settings/{key}')
def set_setting(key:str,body:SettingInput,admin:Admin):
    allowed={'instrument','thresholds','schedules','recipes','filters','notifications','retention','backup','bindings','calibration','session_policy','stock_policy'}
    if key not in allowed: raise HTTPException(422,'Unknown setting')
    def contains_secret(value):
        if isinstance(value,dict):return any(any(word in str(k).lower() for word in ('password','secret','token','private_key','encryption_key')) or contains_secret(v) for k,v in value.items())
        if isinstance(value,list):return any(contains_secret(v) for v in value)
        return False
    if contains_secret(body.value):raise HTTPException(422,'Keep secrets in backend environment, never shared settings')
    from setting_validation import validate_setting
    try:validate_setting(key,body.value)
    except (ValueError,TypeError,AttributeError,OverflowError):raise HTTPException(422,'Configuration has invalid values, dates or structure') from None
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        if key=='bindings':db.execute('SELECT pg_advisory_xact_lock(60415005)')
        prior=db.execute('SELECT value,updated_at FROM flowsync_app.settings WHERE key=%s FOR UPDATE',(key,)).fetchone()
        if prior and str(body.expected_version)!=str(prior['value'].get('_version')):raise HTTPException(409,'Settings changed; reload before applying your reviewed values')
        unchanged=prior is not None and {k:v for k,v in prior['value'].items() if k!='_version'}=={k:v for k,v in body.value.items() if k!='_version'}
        if key=='thresholds':
            for point in ('basin','kitchen','raw','tank2000'):
                db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('inspection:'+point,))
            changed_at=db.execute('SELECT clock_timestamp() AS changed').fetchone()['changed'].isoformat()
            for point,criteria in body.value.items():
                if point=='_version':continue
                old_criteria=prior['value'].get(point,{}) if prior else {}
                current={k:v for k,v in criteria.items() if k!='_changed_at'}
                former={k:v for k,v in old_criteria.items() if k!='_changed_at'}
                criteria['_changed_at']=old_criteria.get('_changed_at',prior['updated_at'].isoformat() if prior else changed_at) if current==former else changed_at
        body.value['_version']=str(uuid4())
        db.execute('INSERT INTO flowsync_app.setting_versions(id,key,value,updated_by) VALUES(%s,%s,%s,%s)',(UUID(body.value['_version']),key,Jsonb(body.value),admin['id']))
        db.execute('INSERT INTO flowsync_app.settings(key,value,updated_by) VALUES(%s,%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_by=excluded.updated_by,updated_at=CASE WHEN %s THEN flowsync_app.settings.updated_at ELSE now() END', (key,Jsonb(body.value),admin['id'],unchanged))
        if key=='thresholds':
            from inspection_rules import waiting_for_criteria
            for row in db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='water_quality' AND payload->>'status'='open' FOR UPDATE").fetchall():
                before=row['payload'];waiting=waiting_for_criteria(before.get('offending',[]),body.value.get(before.get('point'),{}))
                if bool(before.get('waiting_for_criteria',False)) != waiting:
                    updated={**before,'waiting_for_criteria':waiting}
                    db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(updated),row['id']))
                    audit(db,admin,row['id'],'incident_criteria_availability_changed',before,updated,'เกณฑ์ที่ใช้ตรวจซ้ำเปลี่ยนแปลง เหตุยังเปิด')
        audit(db,admin,None,'setting_updated',{'key':key,'value':prior['value']} if prior else None,{'key':key,'value':body.value})
        if key=='recipes' and not unchanged:
            from inspections import ensure_round
            for group in ('tank2000','outlets'):ensure_round(db,admin,group,trigger='recipe:'+body.value['_version']+':'+group,reason='เปลี่ยนสูตรผสมสาร')
    return {'key':key,'value':body.value}

@router.post('/device-commands')
def device_commands(user:SignedIn):
    raise HTTPException(423,'คำสั่งอุปกรณ์จริงยังไม่อยู่ในขอบเขตที่อนุญาต')

class HandoverInput(BaseModel):
    on_site_confirmed:StrictBool

@router.post('/work/{record_id}/handover')
def handover(record_id:UUID,body:HandoverInput,user:SignedIn):
    if body.on_site_confirmed is not True:raise HTTPException(422,'On-site confirmation required')
    with database() as db:
        row=db.execute("SELECT * FROM flowsync_app.records WHERE id=%s AND kind='work' FOR UPDATE",(record_id,)).fetchone()
        if not row:raise HTTPException(404,'Work not found')
        if row['cancelled'] or row['payload'].get('status')=='completed':raise HTTPException(409,'Work already ended')
        before=dict(row['payload']);p={**before,'assigned_to':user['id'],'handover_checked_at':datetime.now(timezone.utc).isoformat(),'handover_checked_by':user['id']}
        result=db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s RETURNING *',(Jsonb(p),record_id)).fetchone()
        audit(db,user,record_id,'handover',before,p,'On-site state reviewed before taking over')
        result.pop('request_hash');return result

class DraftTransferInput(BaseModel):
    record:RecordInput
    original_actor_id:int
    evidence_checked:StrictBool
    reason:str=Field(min_length=1,max_length=2000)
    reauth_token:str

@router.post('/admin/draft-transfers',status_code=201)
def transfer_draft(body:DraftTransferInput,admin:Admin):
    if body.evidence_checked is not True:raise HTTPException(422,'Evidence review required')
    item=body.record
    if item.version!=0 or item.payload.get('form_incomplete'):raise HTTPException(422,'Review a new unsynced draft first')
    if not body.reason.strip():raise HTTPException(422,'Review reason required')
    digest=hashlib.sha256((fingerprint(item)+':transfer:'+str(body.original_actor_id)).encode()).hexdigest()
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        actor=db.execute('SELECT id,active FROM flowsync_app.users WHERE id=%s',(body.original_actor_id,)).fetchone()
        if not actor or actor['active']:raise HTTPException(409,'Transfer is only for a verified revoked account')
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(str(item.id),))
        existing=db.execute('SELECT * FROM flowsync_app.records WHERE id=%s',(item.id,)).fetchone()
        if existing:
            if existing['request_hash']!=digest:raise HTTPException(409,'Conflicting operation; retain both drafts')
            existing.pop('request_hash');return existing
        if item.kind=='calibration' and isinstance(item.payload.get('discrepancy_report'),dict):
            from calibrations import calibration,Discrepancy,store_discrepancy
            raw=item.payload['discrepancy_report']
            try:
                source,_=calibration(db,UUID(str(raw['source_record_id'])))
                report=Discrepancy(id=item.id,measured_rate_ml_per_second=raw['measured_rate_ml_per_second'],reason=raw['reason'],observed_at=item.actual_at)
            except (KeyError,ValueError,TypeError):raise HTTPException(422,'Review the discrepancy source, measured rate and reason') from None
            metadata={'transferred_from':actor['id'],'transferred_by':admin['id'],'transferred_at':datetime.now(timezone.utc).isoformat(),'transfer_reason':body.reason}
            row=store_discrepancy(db,source,report,actor,digest,transfer=metadata)
            audit(db,admin,item.id,'draft_transferred',None,row['payload'],body.reason)
            return row
        # Former sessions and client claims cannot establish current time/controller proof.
        raw=dict(item.payload);raw.pop('measurement_session',None)
        reviewed=item.model_copy(update={'payload':raw})
        payload=clean_payload(reviewed,db,admin)
        payload.update(transferred_from=actor['id'],transferred_by=admin['id'],transferred_at=datetime.now(timezone.utc).isoformat(),transfer_reason=body.reason)
        if item.kind=='work':
            payload['assigned_to']=admin['id']
        row=db.execute('INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,%s,%s,%s,%s,%s) RETURNING *',(item.id,item.kind,actor['id'],Jsonb(payload),item.actual_at,digest)).fetchone()
        if item.kind=='work' and payload.get('status')=='active':
            for resource in sorted(payload['resources']):
                locked=db.execute('INSERT INTO flowsync_app.resource_locks(resource,work_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING resource',(resource,item.id)).fetchone()
                if not locked:raise HTTPException(409,'Resource held by another work order')
        movement(db,item.id,item.kind,payload,cancelled=payload.get('status')=='cancelled')
        audit(db,admin,item.id,'draft_transferred',None,payload,body.reason)
        if item.kind=='inspection':
            from inspections import process_inspection
            process_inspection(db,item.id,payload,item.actual_at,admin)
        row.pop('request_hash');return row

@router.get('/records/{record_id}/revisions')
def revisions(record_id:UUID,user:SignedIn,offset:int=Query(0,ge=0),limit:int=Query(25,ge=1,le=50)):
    with database() as db:
        if not db.execute('SELECT 1 FROM flowsync_app.records WHERE id=%s',(record_id,)).fetchone():raise HTTPException(404,'Record not found')
        rows=db.execute('SELECT a.id,a.actor_id,u.email AS actor,a.action,a.before_value,a.after_value,a.reason,a.created_at FROM flowsync_app.audit a JOIN flowsync_app.users u ON u.id=a.actor_id WHERE record_id=%s ORDER BY a.created_at DESC,a.id DESC LIMIT %s OFFSET %s',(record_id,limit+1,offset)).fetchall()
    from evidence import sanitized
    for row in rows:
        row['before_value']=sanitized(row['before_value']);row['after_value']=sanitized(row['after_value'])
    return {'revisions':rows[:limit],'has_more':len(rows)>limit}
