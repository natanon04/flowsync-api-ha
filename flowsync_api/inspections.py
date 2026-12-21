from datetime import datetime,timedelta,timezone
import math
from uuid import uuid4,UUID
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel
from psycopg.types.json import Jsonb
from accounts import SignedIn,database
from policies import timestamp
from inspection_rules import failing_values,evaluate_incident,waiting_for_criteria
router=APIRouter(prefix='/api/v1',tags=['Inspection evidence'])

class SessionInput(BaseModel):point:str
@router.post('/inspection-sessions')
def start_session(body:SessionInput,user:SignedIn):
    if body.point not in ('raw','tank2000','kitchen','basin'):raise HTTPException(422,'Unknown point')
    with database() as db:
        setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='instrument'").fetchone()
        snapshot=setting['value'] if setting else {}
        row=db.execute('INSERT INTO flowsync_app.measurement_sessions(id,user_id,point,instrument_snapshot) VALUES(%s,%s,%s,%s) RETURNING id,started_at',(uuid4(),user['id'],body.point,Jsonb(snapshot))).fetchone()
    return {**row,'instrument_snapshot':snapshot,'instructions':'Elapsed monotonic time must be retained; wall clock alone is not proof.'}

def measurement_proof(db,body,p,user):
    p['instrument_ready']=False;p['time_trusted']=False
    p.pop('measured_at',None);p.pop('measurement_not_before',None)
    session=p.get('measurement_session')
    if not isinstance(session,dict):return
    if session.get('physical_measurement_after_start') is not True:return
    try:
        raw_elapsed=session['elapsed_ms']
        if type(raw_elapsed) not in (int,float):return
        sid=UUID(str(session['id']));elapsed=float(raw_elapsed)/1000
    except (KeyError,ValueError,TypeError,OverflowError):return
    row=db.execute('SELECT * FROM flowsync_app.measurement_sessions WHERE id=%s AND user_id=%s AND point=%s',(sid,user['id'],p['point'])).fetchone()
    if not row or not math.isfinite(elapsed) or elapsed<0:return
    now=datetime.now(timezone.utc)
    anchor=row['started_at']
    if anchor>now or elapsed>(now-anchor).total_seconds():return
    measured=anchor+timedelta(seconds=elapsed)
    policy=db.execute("SELECT value FROM flowsync_app.settings WHERE key='schedules'").fetchone()
    max_anchor=policy['value'].get('offline_time_max_age_seconds') if policy else None
    if type(max_anchor) not in (int,float):return
    try:valid_max=math.isfinite(max_anchor) and max_anchor>0
    except OverflowError:return
    if not valid_max or (now-anchor).total_seconds()>max_anchor or measured>now:return
    if abs((body.actual_at-measured).total_seconds())>5:return
    instrument=row['instrument_snapshot'];p['instrument_snapshot']=instrument
    p['time_trusted']=True;p['measured_at']=measured.isoformat();p['measurement_not_before']=anchor.isoformat()
    try:p['instrument_ready']=instrument.get('status')=='ready' and timestamp(instrument['valid_until'])>=measured
    except (KeyError,ValueError,TypeError):p['instrument_ready']=False

def retain_late_inspection(db,record_id,p,user,incident_id,reason):
    p['closure_reason']=reason
    db.execute('UPDATE flowsync_app.records SET payload=%s WHERE id=%s',(Jsonb(p),record_id))
    from business import audit
    audit(db,user,record_id,'late_inspection_historical_only',None,{'incident_id':str(incident_id),'measured_at':p['measured_at'],'reason':reason})

def process_inspection(db,record_id,p,actual_at,user):
    if not p.get('measurements'):return
    db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('inspection:'+p['point'],))
    settings={r['key']:r for r in db.execute("SELECT key,value,updated_at FROM flowsync_app.settings WHERE key IN ('thresholds','recipes')").fetchall()}
    criteria=settings.get('thresholds',{}).get('value',{}).get(p['point'],{})
    units=p.get('instrument_snapshot',{}).get('units',{})
    # Unknown/mismatched units cannot be compared even when numeric values look plausible.
    comparable={k:v for k,v in p['measurements'].items() if v.get('unit') and units.get(k)==v.get('unit')}
    # Entry time is an upper bound, not proof the physical measurement happened
    # after an incident. Evaluate ordering and age against the session's lower bound.
    sample={**p,'measured_at':p.get('measurement_not_before',p.get('measured_at',actual_at.isoformat())),'measurements':comparable}
    failed=failing_values(sample,criteria)
    trusted=bool(sample.get('time_trusted') and sample.get('instrument_ready') and set(comparable)=={'EC','TDS','pH','SALT','TEMP'})
    now=datetime.now(timezone.utc)
    system_changed=datetime.min.replace(tzinfo=timezone.utc)
    if p['point']!='raw':
        system_changed=settings.get('recipes',{}).get('updated_at',system_changed)
        downstream=p['point'] in ('kitchen','basin')
        affected=['glass','coarse','anthracite_manganese','carbon','resin','pp','uf'] if downstream else ['glass','coarse']
        changed=db.execute("""SELECT max(GREATEST(actual_at,created_at)) AS changed FROM flowsync_app.records WHERE NOT cancelled AND (
          (kind='filter_change' AND payload->>'asset'=ANY(%s)) OR
          (kind='work' AND payload->>'workflow'='pp_replace' AND payload->>'status'='completed' AND %s) OR
          (kind='batch' AND payload->>'recipe_deviation'='true'))""",(affected,downstream)).fetchone()['changed']
        if changed and changed>system_changed:system_changed=changed
    criteria_changed=criteria.get('_changed_at') or settings.get('thresholds',{}).get('updated_at')
    if criteria_changed:system_changed=max(system_changed,timestamp(criteria_changed))
    # Serialize decisions per physical point, preserving independent household samples.
    existing=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'point'=%s AND payload->>'status'='open' ORDER BY created_at DESC LIMIT 1 FOR UPDATE",(p['point'],)).fetchone()
    if existing and trusted and timestamp(sample['measured_at'])<=timestamp(existing['payload']['opened_at']):
        retain_late_inspection(db,record_id,p,user,existing['id'],'ผลวัดก่อนเหตุเปิด เก็บเป็นประวัติ ไม่นับเกิดซ้ำหรือใช้ปิดเหตุ')
        return
    if not existing and not failed:return
    if not existing and failed and trusted:
        last_closed=db.execute("SELECT id,payload->>'closed_at' AS closed_at FROM flowsync_app.records WHERE kind='incident' AND payload->>'point'=%s AND payload->>'status'='closed' ORDER BY created_at DESC LIMIT 1",(p['point'],)).fetchone()
        if last_closed and last_closed['closed_at'] and timestamp(sample['measured_at'])<=timestamp(last_closed['closed_at']):
            retain_late_inspection(db,record_id,p,user,last_closed['id'],'ผลวัดก่อนเหตุปิด เก็บเป็นประวัติ ไม่เปิดเหตุใหม่')
            return
    if failed:ensure_round(db,user,p['point'],trigger='quality:'+str(record_id),reason='ผลตรวจนอกเกณฑ์ ต้องตรวจซ้ำเฉพาะจุด')
    before=None
    action='updated'
    if existing:
        before=dict(existing['payload'])
        incident=dict(before);iid=existing['id']
        if failed and str(record_id) not in incident.get('links',[]):
            incident['recurrence_count']=incident.get('recurrence_count',1)+1
            incident['last_recurred_at']=actual_at.isoformat()
        incident['system_changed_at']=max(timestamp(incident['system_changed_at']),system_changed).isoformat()
        previous_offending=set(incident.get('offending',[]))
        if failed and trusted and p.get('round_id')==incident.get('source_round_id'):incident['source_trusted']=True
        if failed and trusted:incident['last_failed_at']=sample['measured_at']
        if p.get('round_id') and incident.get('source_round_id')==p['round_id'] and not failed and trusted and incident.get('source_trusted'):
            fence=incident.get('needs_recheck_after')
            last_failed=incident.get('last_failed_at') or incident['opened_at']
            if fence is None or timestamp(last_failed)>timestamp(fence):
                sample['conflict']=True
                incident['needs_recheck_after']=max(timestamp(fence or sample['measured_at']),timestamp(sample['measured_at'])).isoformat()
        incident=evaluate_incident(incident,sample,criteria,max_age_seconds=criteria.get('max_age_seconds'),now=now)
        action='closed' if incident['status']=='closed' else 'conflict' if sample.get('conflict') else 'expanded' if set(incident['offending'])-previous_offending else 'updated'
        incident['last_inspection_id']=str(record_id)
        incident['links']=list(dict.fromkeys(incident.get('links',[])+[str(record_id)]))
        incident['last_results']=p['measurements']
        incident['last_inspector_id']=user['id']
        if action=='closed':incident.update(closed_at=now.isoformat(),closure_evidence_invalidated=False)
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(incident),iid))
    else:
        iid=uuid4();action='opened'
        prior=db.execute("SELECT id FROM flowsync_app.records WHERE kind='incident' AND payload->>'point'=%s ORDER BY created_at DESC LIMIT 1",(p['point'],)).fetchone()
        incident={'source_trusted':trusted,'recurrence_count':1,'last_recurred_at':actual_at.isoformat(),'last_failed_at':sample['measured_at'] if failed and trusted else None,'source_round_id':p.get('round_id'),'type':'water_quality','point':p['point'],'status':'open','offending':failed,'opened_at':now.isoformat(),'system_changed_at':system_changed.isoformat(),'thresholds_at_open':criteria,'links':[str(record_id)],'previous_incident_id':str(prior['id']) if prior else None,'last_results':p['measurements'],'recipients':[r['id'] for r in db.execute('SELECT id FROM flowsync_app.users WHERE active').fetchall()]}
        db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)",(iid,user['id'],Jsonb(incident),now,'system:'+str(iid)))
    if action=='closed':
        p.update(closure_eligible=True,closed_incident_id=str(iid),closure_evaluated_at=now.isoformat(),closure_reason='ผลนี้ใช้ปิดเหตุจากการประเมินของบริการแล้ว')
        db.execute('UPDATE flowsync_app.records SET payload=%s WHERE id=%s',(Jsonb(p),record_id))
    from business import audit
    audit(db,user,iid,'incident_'+action,before,incident,'Derived from inspection '+str(record_id))
    if action in ('opened','closed','expanded','conflict'):
        for recipient in incident.get('recipients',[]):
            db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,iid,action,Jsonb({'point':p['point'],'results':p['measurements'],'inspector_id':user['id'],'incident_status':incident['status']})))

POINT_GROUPS={'raw':['raw'],'tank2000':['tank2000'],'outlets':['kitchen','basin'],'kitchen':['kitchen'],'basin':['basin']}

def ensure_round(db,user,group,*,trigger=None,reason=None):
    required=POINT_GROUPS.get(group)
    if not required:raise HTTPException(422,'Unknown inspection group')
    db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('inspection-round:'+group,))
    if trigger:
        prior=db.execute('SELECT * FROM flowsync_app.inspection_rounds WHERE trigger_keys @> %s LIMIT 1',(Jsonb([trigger]),)).fetchone()
        if prior:return prior
    # Only merge an unstarted round. Results from before a system change stay in their old round.
    existing=db.execute("SELECT q.* FROM flowsync_app.inspection_rounds q WHERE q.point_group=%s AND NOT EXISTS(SELECT 1 FROM flowsync_app.records r WHERE r.kind='inspection' AND r.payload->>'round_id'=q.id::text) ORDER BY q.created_at DESC LIMIT 1 FOR UPDATE",(group,)).fetchone()
    if existing:
        triggers=existing['trigger_keys']+([trigger] if trigger else [])
        reasons=existing['reasons']+([reason] if reason and reason not in existing['reasons'] else [])
        return db.execute('UPDATE flowsync_app.inspection_rounds SET trigger_keys=%s,reasons=%s WHERE id=%s RETURNING *',(Jsonb(triggers),Jsonb(reasons),existing['id'])).fetchone()
    return db.execute('INSERT INTO flowsync_app.inspection_rounds(id,user_id,point_group,required_points,trigger_keys,reasons) VALUES(%s,%s,%s,%s,%s,%s) RETURNING *',(uuid4(),user['id'],group,Jsonb(required),Jsonb([trigger] if trigger else []),Jsonb([reason] if reason else []))).fetchone()

class RoundInput(BaseModel):group:str
@router.post('/inspection-rounds',status_code=201)
def start_round(body:RoundInput,user:SignedIn):
    with database() as db:return ensure_round(db,user,body.group,reason='ผู้ดูแลระบบน้ำเปิดรอบด้วยตนเอง')

def record_inspection_triggers(db,record_id,kind,p,user,version):
    if p.get('status')=='cancelled':return
    groups=[];reason=None
    if kind=='filter_change' and (p.get('evidence_count',0)>0 or p.get('evidence_exception')):
        groups=['tank2000','outlets'] if p.get('asset') in ('glass','coarse') else ['outlets'];reason='เปลี่ยนกรองหรือสารกรองยกถัง'
    elif kind=='work' and p.get('workflow')=='pp_replace' and p.get('status')=='completed':groups=['outlets'];reason='เปลี่ยน PP'
    elif kind=='report':groups=[p['point']];reason='รายงานน้ำผิดปกติ'
    elif kind=='batch' and p.get('recipe_deviation') is True:groups=['tank2000','outlets'];reason='ปริมาณผสมจริงต่างจากสูตรที่อ้าง ต้องตรวจซ้ำ'
    for group in groups:ensure_round(db,user,group,trigger=f'record:{record_id}:v{version}:{group}',reason=reason)

@router.get('/inspection-rounds')
def rounds(user:SignedIn):
    with database() as db:
        result=db.execute('SELECT * FROM flowsync_app.inspection_rounds ORDER BY created_at DESC LIMIT 200').fetchall()
        samples=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='inspection' AND NOT cancelled").fetchall()
    for r in result:
        current=[s for s in samples if s['payload'].get('round_id')==str(r['id'])]
        complete={s['payload']['point'] for s in current if s['payload'].get('complete')}
        evidence={s['payload']['point'] for s in current if s['payload'].get('complete') and (s['payload'].get('evidence_count',0)>0 or s['payload'].get('evidence_exception'))}
        r['remaining_points']=[p for p in r['required_points'] if p not in complete]
        r['status']='open' if r['remaining_points'] else 'awaiting_evidence' if any(p not in evidence for p in r['required_points']) else 'completed'
        r['sample_ids']=[s['id'] for s in current]
    return {'rounds':result,'limit':200}

def invalidate_changed_closure(db,row,p,actual_at,user,reason):
    """A revised/cancelled closing measurement is no longer sufficient evidence.
    Keep the historical closure, label invalidation and require a new point-specific recheck.
    """
    old=row['payload']
    changed=p.get('status')=='cancelled' or actual_at!=row['actual_at'] or any(p.get(k)!=old.get(k) for k in ('point','measurements'))
    if not changed:return
    for point in sorted({str(old.get('point')),str(p.get('point'))}):db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('inspection:'+point,))
    prior=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='water_quality' AND payload->>'status'='closed' AND payload->>'last_inspection_id'=%s AND NOT (payload ? 'closure_invalidated_by') FOR UPDATE",(str(row['id']),)).fetchall()
    if not prior:return
    from business import audit
    now=datetime.now(timezone.utc).isoformat()
    for previous in prior:
        before=previous['payload'];point=before['point']
        marked={**before,'closure_invalidated_by':str(row['id']),'closure_invalidated_at':now,'closure_invalidated_reason':reason,'closure_invalidated_record_version':row['version']+1}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(marked),previous['id']))
        audit(db,user,previous['id'],'closure_evidence_invalidated',before,marked,reason)
        existing=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='water_quality' AND payload->>'point'=%s AND payload->>'status'='open' FOR UPDATE",(point,)).fetchone()
        iid=existing['id'] if existing else uuid4()
        state=dict(existing['payload']) if existing else {**before,'status':'open','opened_at':now,'system_changed_at':now,'previous_incident_id':str(previous['id']),'recurrence_count':1,'source_trusted':False,'source_round_id':None,'recipients':[r['id'] for r in db.execute('SELECT id FROM flowsync_app.users WHERE active').fetchall()]}
        state['offending']=sorted(set(state.get('offending',[])) | set(before.get('offending',[])))
        setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='thresholds'").fetchone()
        criteria=setting['value'].get(point,{}) if setting else {}
        state['waiting_for_criteria']=waiting_for_criteria(state['offending'],criteria)
        for key in ('closed_at','closed_by'):state.pop(key,None)
        state.update(closure_evidence_invalidated=True,invalidation_reason=reason,needs_recheck_after=now,links=list(dict.fromkeys(state.get('links',[])+[str(row['id']),str(previous['id'])])))
        if existing:db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(state),iid))
        else:db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)",(iid,user['id'],Jsonb(state),now,'system:'+str(iid)))
        audit(db,user,iid,'recheck_after_closure_revision',existing['payload'] if existing else None,state,reason)
        ensure_round(db,user,point,trigger='closure-revision:'+str(row['id'])+':'+str(row['version']+1),reason='หลักฐานปิดเหตุถูกแก้หรือยกเลิก ต้องตรวจซ้ำใหม่')
        for recipient in state['recipients']:db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,iid,'recheck_required',Jsonb({'point':point,'reason':reason,'incident_status':'open','source_record_id':str(row['id'])})))
