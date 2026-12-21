"""Recorded calibration evidence and member approval; never a pump transport."""
import math
import statistics
from datetime import datetime,timedelta,timezone
from uuid import UUID,uuid4
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,Field,StrictBool,StrictInt
from psycopg.types.json import Jsonb
from accounts import SignedIn,Admin,database
from business import audit
router=APIRouter(prefix='/api/v1',tags=['Calibration evidence'])

def lock_pump_rate(db,chemical):
    db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('calibration-rate:'+str(chemical),))

def discrepancy_report_time(detail):
    from policies import timestamp
    try:
        result=timestamp(detail['reported_at'])
        return result if result<=datetime.now(timezone.utc) else None
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError):return None

def discrepancy_review_time(db,record_id,detail):
    from policies import timestamp
    from evidence import sanitized
    rows=db.execute("SELECT after_value FROM flowsync_app.audit WHERE record_id=%s AND action='calibration_discrepancy_history_reviewed' ORDER BY id DESC",(record_id,)).fetchall()
    for row in rows:
        value=row['after_value']
        if not isinstance(value,dict) or value.get('reviewed_detail')!=sanitized(detail) or value.get('historical_time_recovered') is not False:continue
        try:return timestamp(value['reviewed_at'])
        except (KeyError,TypeError,ValueError,AttributeError,OverflowError):continue
    return None

def discrepancy_summary(detail):
    if not isinstance(detail,dict):return None
    return {key:detail[key] for key in ('reason','reported_at','observed_at','measured_rate_ml_per_second','reported_by') if key in detail}

@router.get('/calibrations/unverified-discrepancies')
def unverified_discrepancies(chemical:str,admin:Admin):
    if chemical not in ('alum','chlorine','soda'):raise HTTPException(422,'Unknown pump')
    with database() as db:
        rows=db.execute("SELECT id,user_id,version,created_at,payload->'links' AS links,payload->'discrepancy' AS detail FROM flowsync_app.records WHERE kind='calibration' AND payload->>'chemical'=%s AND payload ? 'discrepancy' ORDER BY created_at DESC,id",(chemical,)).fetchall()
        return {'chemical':chemical,'reports':[{'id':row['id'],'version':row['version'],'actor_id':row['user_id'],'received_at':row['created_at'],'links':row['links'],'detail':discrepancy_summary(row['detail']),'reviewed_at':discrepancy_review_time(db,row['id'],row['detail'])} for row in rows if discrepancy_report_time(row['detail']) is None]}

class HistoryReview(BaseModel):
    expected_version:StrictInt=Field(ge=1)
    evidence_reviewed:StrictBool
    preserve_uncertainty:StrictBool
    reason:str=Field(min_length=1,max_length=2000)
    reauth_token:str

@router.post('/calibrations/{record_id}/review-discrepancy-history')
def review_discrepancy_history(record_id:UUID,body:HistoryReview,admin:Admin):
    from business import require_reauth
    if body.evidence_reviewed is not True or body.preserve_uncertainty is not True or not body.reason.strip():raise HTTPException(422,'Review evidence and confirm historical time remains uncertain')
    with database() as db:
        try:require_reauth(db,admin,body.reauth_token)
        except HTTPException as error:
            if error.status_code!=403:raise
            raise HTTPException(403,{'code':'calibration_history_reauth_required'}) from None
        actor=db.execute('SELECT role,active FROM flowsync_app.users WHERE id=%s FOR SHARE',(admin['id'],)).fetchone()
        if not actor or not actor['active'] or actor['role']!='admin':raise HTTPException(403,'Active administrator access required')
        row,_=calibration(db,record_id)
        if row['version']!=body.expected_version:raise HTTPException(409,{'code':'calibration_history_changed'})
        if 'discrepancy' not in row['payload']:raise HTTPException(404,'Discrepancy report not found')
        detail=row['payload']['discrepancy'];chemical=row['payload'].get('chemical')
        if chemical not in ('alum','chlorine','soda'):raise HTTPException(409,'Unknown pump requires separate review')
        lock_pump_rate(db,chemical)
        if discrepancy_report_time(detail) is not None:raise HTTPException(409,'This report has a usable server report time')
        previous=discrepancy_review_time(db,record_id,detail)
        if previous:return {'reviewed_at':previous,'historical_time_recovered':False,'history_recalculated':False,'device_command_sent':False}
        now=datetime.now(timezone.utc)
        after={'chemical':chemical,'reviewed_by':admin['id'],'reviewed_at':now.isoformat(),'reviewed_detail':detail,'historical_time_recovered':False,'reason':body.reason.strip()}
        audit(db,admin,record_id,'calibration_discrepancy_history_reviewed',None,after,body.reason.strip())
        return {'reviewed_at':now,'historical_time_recovered':False,'history_recalculated':False,'device_command_sent':False}

def finite_number(value):
    if type(value) not in (int,float):return False
    try:return math.isfinite(value)
    except OverflowError:return False

def proposal(samples,policy):
    needed=policy.get('min_samples');variance=policy.get('max_variance_pct');maximum=policy.get('max_seconds');interval=policy.get('interval_days')
    if not finite_number(needed) or needed<=0 or int(needed)!=needed or not all(finite_number(v) and v>0 for v in (maximum,interval)) or not finite_number(variance) or variance<0:return {'ready':False,'reason':'ยังไม่ตั้งจำนวนขั้นต่ำ/เพดาน/ความแปรปรวน/รอบสอบเทียบ'}
    rates=[]
    for sample in samples:
        duration=sample.get('duration_seconds');volume=sample.get('volume_ml')
        if sample.get('interrupted') or not all(finite_number(v) and v>0 for v in (duration,volume)) or duration>maximum:return {'ready':False,'reason':'มีผลไม่สมบูรณ์หรือเกินเพดาน ต้องเริ่มชุดใหม่/ตรวจผล'}
        rate=volume/duration
        if not math.isfinite(rate) or rate<=0:return {'ready':False,'reason':'คำนวณอัตราจากผลที่บันทึกไม่ได้ กรุณาตรวจค่าที่วัด'}
        rates.append(rate)
    if len(rates)<needed:return {'ready':False,'reason':'ยังไม่ครบจำนวนขั้นต่ำ','remaining':needed-len(rates),'rates':rates}
    try:
        mean=statistics.mean(rates);cv=statistics.stdev(rates)/mean*100 if len(rates)>1 else 0
    except (OverflowError,ZeroDivisionError):return {'ready':False,'reason':'คำนวณอัตราจากผลที่บันทึกไม่ได้ กรุณาตรวจค่าที่วัด'}
    if not math.isfinite(mean) or mean<=0 or not math.isfinite(cv):return {'ready':False,'reason':'คำนวณอัตราจากผลที่บันทึกไม่ได้ กรุณาตรวจค่าที่วัด'}
    return {'ready':cv<=variance,'reason':'รอสมาชิกยืนยันข้อเสนอ' if cv<=variance else 'ผลแปรปรวนสูง ต้องวัดเพิ่มหรือเริ่มชุดใหม่','rates':rates,'rate_ml_per_second':mean,'variation_percent':cv,'approved':False}

def record_proposal(row,policy):
    result=proposal(row['payload'].get('samples',[]),policy)
    if row['cancelled']:result.update(ready=False,reason='ชุดนี้ยกเลิกแล้ว ไม่ใช้เป็นอัตราใหม่')
    if row['payload'].get('interrupted'):result.update(ready=False,reason='ชุดถูกขัดจังหวะ เก็บผลเดิมและเริ่มชุดใหม่')
    if policy.get('interval_days'):
        try:until=row['actual_at']+timedelta(days=policy['interval_days'])
        except (OverflowError,TypeError,ValueError):
            result.update(ready=False,reason='รอบสอบเทียบที่ตั้งไว้คำนวณวันหมดอายุไม่ได้ กรุณาตรวจการตั้งค่า')
            return result
        result['valid_until']=until.isoformat()
        if row['actual_at']>datetime.now(timezone.utc) or until<=datetime.now(timezone.utc):result.update(ready=False,reason='เวลาทำจริงไม่อยู่ในรอบสอบเทียบที่ใช้ได้ ต้องเก็บผลชุดใหม่')
    return result

def calibration(db,record_id):
    row=db.execute("SELECT * FROM flowsync_app.records WHERE id=%s AND kind='calibration' FOR UPDATE",(record_id,)).fetchone()
    if not row:raise HTTPException(404,'Calibration not found')
    setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='calibration'").fetchone()
    policy=setting['value'].get(row['payload'].get('chemical'),{}) if setting else {}
    return row,policy

@router.get('/calibrations/{record_id}/proposal')
def get_proposal(record_id:UUID,user:SignedIn):
    with database() as db:
        row,policy=calibration(db,record_id)
        lock=db.execute("SELECT l.work_id,r.payload->>'chemical' AS chemical FROM flowsync_app.resource_locks l JOIN flowsync_app.records r ON r.id=l.work_id WHERE l.resource='calibration:system'").fetchone()
    return {'record':row,'policy':policy,'proposal':record_proposal(row,policy),'active_calibration_id':lock['work_id'] if lock else None,'active_calibration_chemical':lock['chemical'] if lock else None,'device_commands_enabled':False}

@router.post('/calibrations/{record_id}/begin')
def begin(record_id:UUID,user:SignedIn):
    with database() as db:
        row,policy=calibration(db,record_id)
        if row['cancelled'] or row['payload'].get('rate_approved') or row['payload'].get('interrupted'):raise HTTPException(409,'Calibration ended; create a new set')
        ceiling=policy.get('max_seconds')
        if not finite_number(ceiling) or ceiling<=0:raise HTTPException(422,'Configure per-pump safety ceiling before starting a collection flow')
        locked=db.execute("INSERT INTO flowsync_app.resource_locks(resource,work_id) VALUES('calibration:system',%s) ON CONFLICT DO NOTHING RETURNING work_id",(record_id,)).fetchone()
        if not locked:
            current=db.execute("SELECT work_id FROM flowsync_app.resource_locks WHERE resource='calibration:system'").fetchone()
            if not current or current['work_id']!=record_id:raise HTTPException(409,'Another pump calibration is active')
        p={**row['payload'],'status':'collecting','stop_verified':None,'collection_generation':str(uuid4()),'collection_started_by':user['id']}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(p),record_id))
        audit(db,user,record_id,'calibration_collection_started',row['payload'],p)
    return {'payload':p,'device_command_sent':False}

class StopObservation(BaseModel):observed_stopped:StrictBool
@router.post('/calibrations/{record_id}/verify-stop')
def verify_stop(record_id:UUID,body:StopObservation,user:SignedIn):
    with database() as db:
        row,policy=calibration(db,record_id);before=row['payload']
        current=db.execute("SELECT work_id FROM flowsync_app.resource_locks WHERE resource='calibration:system' FOR UPDATE").fetchone()
        if not current or current['work_id']!=record_id:raise HTTPException(409,'Start the recorded collection flow before verifying its stop state')
        if before.get('status') not in {'collecting','paused','review_pending'}:raise HTTPException(409,'Begin a fresh collection before checking stop')
        p={**before,'stop_verified':{'by':user['id'],'at':datetime.now(timezone.utc).isoformat(),'observed_stopped':body.observed_stopped,'collection_generation':before.get('collection_generation')},'status':'review_pending' if body.observed_stopped else 'paused'}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(p),record_id))
        audit(db,user,record_id,'on_site_pump_stop_check',before,p)
        matching=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='pump_not_stopped' AND payload->>'chemical'=%s AND payload->>'status'='open' FOR UPDATE",(p.get('chemical'),)).fetchall()
        now=datetime.now(timezone.utc)
        if not body.observed_stopped:
            if matching:
                incident=dict(matching[0]['payload']);iid=matching[0]['id']
                incident.update(recurrence_count=incident.get('recurrence_count',1)+1,last_recurred_at=now.isoformat())
                db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(incident),iid))
                audit(db,user,iid,'pump_stop_mismatch_repeated',matching[0]['payload'],incident)
            else:
                iid=uuid4()
                incident={'type':'pump_not_stopped','status':'open','chemical':p.get('chemical'),'calibration_id':str(record_id),'links':[str(record_id)],'opened_at':now.isoformat(),'recurrence_count':1,'recipients':[r['id'] for r in db.execute('SELECT id FROM flowsync_app.users WHERE active').fetchall()]}
                db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)",(iid,user['id'],Jsonb(incident),now,'system:'+str(iid)))
                audit(db,user,iid,'pump_stop_mismatch_opened',None,incident)
                for recipient in incident['recipients']:db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,iid,'mismatch',Jsonb({'incident_status':'open','inspector_id':user['id']})))
        else:
            for fault in matching:
                closed={**fault['payload'],'status':'closed','closed_at':now.isoformat(),'closed_by':user['id'],'on_site_stopped':True}
                db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(closed),fault['id']))
                audit(db,user,fault['id'],'pump_stop_mismatch_closed',fault['payload'],closed,'Member physically checked the stopped pump')
                for recipient in closed.get('recipients',[]):db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,fault['id'],'checked',Jsonb({'incident_status':'closed','inspector_id':user['id'],'closed_at':now.isoformat()})))
    return {'payload':p,'resource_lock_retained':True,'device_command_sent':False}

class Decision(BaseModel):
    accept:StrictBool
    reason:str|None=Field(None,max_length=2000)
@router.post('/calibrations/{record_id}/decision')
def decide(record_id:UUID,body:Decision,user:SignedIn):
    with database() as db:
        row,policy=calibration(db,record_id);p=dict(row['payload'])
        if body.accept:
            lock_pump_rate(db,p.get('chemical'))
            reports=db.execute("SELECT id,payload->'discrepancy' AS detail FROM flowsync_app.records WHERE kind='calibration' AND payload->>'chemical'=%s AND payload ? 'discrepancy'",(p.get('chemical'),)).fetchall()
            for report in reports:
                reported=discrepancy_report_time(report['detail']) or discrepancy_review_time(db,report['id'],report['detail'])
                if reported is None:raise HTTPException(409,{'code':'calibration_history_unverified','message':'ตรวจเวลารายงานความคลาดเคลื่อนไม่ได้ ต้องทบทวนก่อนยืนยันอัตรา'})
                if reported>=row['created_at']:raise HTTPException(409,{'code':'calibration_discrepancy_after_start','message':'พบความคลาดเคลื่อนหลังเริ่มชุดนี้ ต้องเริ่มชุดสอบเทียบใหม่'})
        if p.get('rate_approved'):raise HTTPException(409,'Already approved; create a new set')
        if not (p.get('stop_verified') or {}).get('observed_stopped'):raise HTTPException(409,'Physical/on-site stop confirmation required; output OFF alone is insufficient')
        active=db.execute("SELECT work_id FROM flowsync_app.resource_locks WHERE resource='calibration:system' FOR UPDATE").fetchone()
        if not active or active['work_id']!=record_id or p['stop_verified'].get('collection_generation')!=p.get('collection_generation'):raise HTTPException(409,'A matching active collection and fresh stop observation are required')
        proposed=record_proposal(row,policy)
        if body.accept and not proposed['ready']:raise HTTPException(422,proposed['reason'])
        reason=body.reason.strip() if body.reason else None
        if not body.accept and not reason:raise HTTPException(422,'Rejection reason required')
        now=datetime.now(timezone.utc)
        p.update(status='approved' if body.accept else 'rejected',rate_approved=body.accept,decision_by=user['id'],decision_at=now.isoformat(),decision_reason=reason,proposal=proposed)
        if body.accept:
            db.execute('INSERT INTO flowsync_app.calibration_rates(id,record_id,chemical,rate_ml_per_second,approved_by,approved_at,valid_until,snapshot) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(uuid4(),record_id,p['chemical'],proposed['rate_ml_per_second'],user['id'],now,row['actual_at']+timedelta(days=policy['interval_days']),Jsonb(p)))
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(p),record_id))
        db.execute('DELETE FROM flowsync_app.resource_locks WHERE work_id=%s',(record_id,))
        audit(db,user,record_id,'calibration_approved' if body.accept else 'calibration_rejected',row['payload'],p,reason)
    return {'payload':p,'effective_from':now,'history_recalculated':False,'stock_waste_movement_created':False}

class FinishCollection(BaseModel):reason:str=Field(min_length=1,max_length=2000)
@router.post('/calibrations/{record_id}/finish-incomplete')
def finish_incomplete(record_id:UUID,body:FinishCollection,user:SignedIn):
    with database() as db:
        row,policy=calibration(db,record_id);before=row['payload']
        lock=db.execute("SELECT work_id FROM flowsync_app.resource_locks WHERE resource='calibration:system' FOR UPDATE").fetchone()
        proof=before.get('stop_verified') or {}
        if not lock or lock['work_id']!=record_id or proof.get('observed_stopped') is not True or proof.get('collection_generation')!=before.get('collection_generation'):raise HTTPException(409,'Matching on-site stop proof required before releasing the collection lock')
        if not body.reason.strip():raise HTTPException(422,'Reason required')
        p={**before,'status':'incomplete','interrupted':True,'rate_approved':False,'ended_by':user['id'],'ended_at':datetime.now(timezone.utc).isoformat(),'end_reason':body.reason}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(p),record_id))
        db.execute('DELETE FROM flowsync_app.resource_locks WHERE work_id=%s',(record_id,))
        audit(db,user,record_id,'calibration_ended_incomplete',before,p,body.reason)
    return {'payload':p,'resource_lock_released':True,'device_command_sent':False,'stock_waste_movement_created':False}

class Discrepancy(BaseModel):
    id:UUID
    measured_rate_ml_per_second:float=Field(gt=0,allow_inf_nan=False)
    reason:str=Field(min_length=1,max_length=2000)
    observed_at:datetime|None=None

def store_discrepancy(db,source,body,user,digest,*,transfer=None):
    if not body.reason.strip():raise HTTPException(422,'Measured discrepancy needs a reason')
    now=datetime.now(timezone.utc);observed=body.observed_at or now
    if observed.tzinfo is None or observed>now+timedelta(seconds=5):raise HTTPException(422,'Observation time must include timezone and not be in the future')
    db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('calibration-discrepancy:'+str(body.id),))
    existing=db.execute('SELECT * FROM flowsync_app.records WHERE id=%s',(body.id,)).fetchone()
    if existing:
        if existing['request_hash']!=digest:raise HTTPException(409,'Discrepancy ID already used for different evidence')
        existing.pop('request_hash',None);return existing
    chemical=source['payload']['chemical']
    lock_pump_rate(db,chemical)
    reported_at=datetime.now(timezone.utc)
    detail={'measured_rate_ml_per_second':body.measured_rate_ml_per_second,'reason':body.reason,'reported_by':user['id'],'reported_at':reported_at.isoformat(),'observed_at':observed.isoformat(),'time_trusted':False}
    p={'chemical':chemical,'samples':[],'status':'incomplete','interrupted':False,'rate_approved':False,'discrepancy':detail,'links':[str(source['id'])],'note':body.reason,'photos':[],'evidence_count':0,**(transfer or {})}
    row=db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'calibration',%s,%s,%s,%s) RETURNING *",(body.id,user['id'],Jsonb(p),observed,digest)).fetchone()
    db.execute('UPDATE flowsync_app.calibration_rates SET suspended=true WHERE chemical=%s',(chemical,))
    audit(db,user,body.id,'pump_rate_discrepancy',None,p,body.reason)
    recipients={user['id'],source['user_id']}|{r['id'] for r in db.execute("SELECT id FROM flowsync_app.users WHERE active AND role='admin'").fetchall()}
    for recipient in recipients:db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,body.id,'calibration_required',Jsonb({'chemical':chemical,'reason':body.reason,'rate_suspended':True,'device_command_sent':False,'category':'chemicals'})))
    row.pop('request_hash',None);return row

@router.post('/calibrations/{record_id}/report-discrepancy',status_code=201)
def report_discrepancy(record_id:UUID,body:Discrepancy,user:SignedIn):
    import hashlib,json
    digest=hashlib.sha256(json.dumps({'source':str(record_id),'user_id':user['id'],**body.model_dump(mode='json')},sort_keys=True).encode()).hexdigest()
    with database() as db:
        source,_=calibration(db,record_id)
        return store_discrepancy(db,source,body,user,digest)

def rate_status(db):
    now=datetime.now(timezone.utc)
    rows=db.execute('''SELECT rates.*, records.actual_at AS calibrated_at
        FROM flowsync_app.calibration_rates AS rates
        JOIN flowsync_app.records AS records ON records.id=rates.record_id
        ORDER BY rates.approved_at DESC,rates.id''').fetchall()
    result={}
    for chemical in ('alum','chlorine','soda'):
        row=next((r for r in rows if r['chemical']==chemical),None)
        state='unknown' if row is None else 'suspended' if row['suspended'] else 'expired' if row['valid_until']<=now else 'unknown' if row['approved_at']>now else 'ready'
        reason={
            'unknown':'ยังไม่มีอัตราสอบเทียบที่ยืนยันและใช้ได้',
            'suspended':'อัตราปั๊มถูกระงับเพื่อตรวจความคลาดเคลื่อน',
            'expired':'อัตราสอบเทียบหมดรอบ ต้องยืนยันอัตราใหม่',
            'ready':'ยังไม่มีประวัติเวลาปั๊มที่ตรวจสอบได้และยังตรวจสอบยอดเริ่มต้นของน้ำยาชุดปัจจุบันเพื่อคำนวณไม่ได้',
        }[state]
        result[chemical]={'status':state,'rate_ml_per_second':float(row['rate_ml_per_second']) if state=='ready' else None,'calibrated_at':row['calibrated_at'] if row else None,'effective_from':row['approved_at'] if row else None,'valid_until':row['valid_until'] if row else None,'record_id':str(row['record_id']) if row else None,'backfill_allowed':False,'depletion_forecast':None,'forecast_reason':reason}
    return result

def enqueue_missing_rate_notices(db,rates,users):
    """Record routine readiness conditions without claiming physical pump state."""
    admins=[user for user in users if user['role']=='admin']
    if not admins:return
    now=datetime.now(timezone.utc)
    existing=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='calibration_missing' AND payload->>'status'='open' AND NOT cancelled FOR UPDATE").fetchall()
    active={}
    for row in existing:
        chemical=row['payload'].get('chemical');rate=rates.get(chemical)
        if chemical in ('alum','chlorine') and rate and rate['status']=='unknown' and rate['record_id'] is None and chemical not in active:
            active[chemical]=row
        else:
            after={**row['payload'],'status':'closed','closed_at':now.isoformat(),'resolution':'readiness_changed'}
            db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(after),row['id']))
            audit(db,admins[0],row['id'],'calibration_missing_condition_changed',row['payload'],after,'Readiness condition changed; physical state not inferred')
    for chemical in ('alum','chlorine'):
        rate=rates.get(chemical)
        if not rate or rate['status']!='unknown' or rate['record_id'] is not None:continue
        row=active.get(chemical)
        if row:iid=row['id']
        else:
            iid=uuid4();payload={'type':'calibration_missing','chemical':chemical,'status':'open','opened_at':now.isoformat(),'actor_source':'due_worker'}
            db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)",(iid,admins[0]['id'],Jsonb(payload),now,'system:'+str(iid)))
            audit(db,admins[0],iid,'calibration_missing_detected',None,payload,'No approved rate is recorded; no device command')
        for admin in admins:
            prior=db.execute("SELECT 1 FROM flowsync_app.notification_outbox WHERE recipient_id=%s AND incident_id=%s AND kind='routine' AND status<>'superseded' LIMIT 1",(admin['id'],iid)).fetchone()
            if prior:continue
            payload={'routine_key':'calibration_missing:'+chemical,'category':'chemicals','chemical':chemical,'anchor_id':str(iid)}
            db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'routine',%s)",(uuid4(),admin['id'],iid,Jsonb(payload)))
