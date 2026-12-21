"""Reviewed shared household usage meter. Read-only HA; no backfill or wash-water guesses."""
from datetime import datetime,timezone
from uuid import UUID,uuid4
from pydantic import BaseModel,Field,ConfigDict,StrictBool
from fastapi import APIRouter,HTTPException
from psycopg.types.json import Jsonb
from accounts import SignedIn,Admin,database
from business import require_reauth,audit
from filter_rules import counter_update
router=APIRouter(prefix='/api/v1/filter-meter',tags=['Reviewed household usage meter'])
ASSETS=('anthracite_manganese','carbon','resin','pp','uf')
KEY='_filter_meter'
SCOPE='Only measured household usage after PP/UF; unmetered wash water excluded.'

def load(db):
    row=db.execute('SELECT value FROM flowsync_app.settings WHERE key=%s',(KEY,)).fetchone()
    return dict(row['value']) if row else {'active':False,'confirmed_liters':None,'uncertain':False,'water_scope':SCOPE}

def store(db,state,actor):
    db.execute('INSERT INTO flowsync_app.settings(key,value,updated_by) VALUES(%s,%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()', (KEY,Jsonb(state),actor))

def latest_changes(db):
    rows=db.execute("SELECT id,kind,payload,actual_at FROM flowsync_app.records WHERE NOT cancelled AND (kind='filter_change' OR (kind='work' AND payload->>'workflow'='pp_replace' AND payload->>'status'='completed')) ORDER BY actual_at DESC,created_at DESC").fetchall()
    result={asset:'existing' for asset in ASSETS}
    for asset in ASSETS:
        latest=next((r for r in rows if ((r['kind']=='filter_change' and r['payload'].get('asset')==asset and r['payload'].get('full_vessel')) or (asset=='pp' and r['kind']=='work')) and (r['payload'].get('evidence_count',0)>0 or r['payload'].get('evidence_exception'))),None)
        if latest:result[asset]=str(latest['id'])
    return result

def update_asset_baselines(db,state):
    from policies import timestamp
    bases=state.setdefault('asset_baselines',{})
    for asset,change in latest_changes(db).items():
        bases.setdefault(asset,{})
        now=datetime.now(timezone.utc)
        current=bases[asset].get(change)
        reset=current is None
        if change!='existing':
            row=db.execute('SELECT actual_at FROM flowsync_app.records WHERE id=%s AND NOT cancelled',(change,)).fetchone()
            try:
                changed=timestamp(row['actual_at']) if row else None
                if changed is None or changed>now:continue
                if current and changed>timestamp(current.get('started_at')):reset=True
                if current and not current.get('source_observed_at'):reset=True
                if current and current.get('source_observed_at') and changed>timestamp(current['source_observed_at']):reset=True
                if reset and timestamp(state.get('observed_at'))<changed:continue
            except (ValueError,TypeError,AttributeError,OverflowError):
                continue
        if reset:
            previous=[]
            if current:
                previous=[*current.get('previous_baselines',[]),{k:v for k,v in current.items() if k!='previous_baselines'}]
            bases[asset][change]={'counter_total':state['confirmed_liters'],'started_at':now.isoformat(),'source_observed_at':state.get('observed_at'),'volume_history_complete':False,'previous_baselines':previous}

def reading_valid(reading):
    import math
    value=reading.get('value')
    return reading.get('quality')=='fresh' and type(value) in (int,float) and math.isfinite(value) and value>=0 and reading.get('unit')=='L'

def observe(db,reading):
    db.execute('SELECT pg_advisory_xact_lock(60415005)')
    state=load(db)
    if not state.get('active'):return state
    binding_row=db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
    bindings=binding_row['value'] if binding_row and isinstance(binding_row['value'],dict) else {}
    binding=bindings.get('household_usage',{})
    configured_entity=binding.get('entity_id') if isinstance(binding,dict) else None
    if not configured_entity or reading.get('entity_id')!=configured_entity:
        # A request made before rebinding can complete after a reviewed rebase.
        # It must not freeze or advance the new meter's counter.
        state['source_quality']='unknown'
        store(db,state,state['reviewed_by']);return state
    state['source_quality']=reading.get('quality','unknown')
    if reading.get('fresh_semantics_conflict') is True:
        # Ignore a delayed contradictory response older than the latest
        # accepted observation; it cannot describe the current source.
        from policies import timestamp
        try:current=timestamp(reading.get('observed_at'))>=timestamp(state.get('observed_at'))
        except (ValueError,TypeError,AttributeError,OverflowError):current=False
        if current and not state.get('uncertain'):
            state.update(uncertain=True,uncertain_since=state.get('observed_at'),revision=str(uuid4()),uncertainty_reason='ชนิดข้อมูลมิเตอร์ไม่ใช่ตัวนับสะสม ต้องตรวจแหล่งและตั้งต้นใหม่')
    if not reading_valid(reading):
        store(db,state,state['reviewed_by']);return state
    if reading.get('entity_id')==state.get('entity_id') and state.get('observed_at'):
        from policies import timestamp
        try:
            incoming=timestamp(reading.get('observed_at'))
            previous=timestamp(state['observed_at'])
        except (ValueError,TypeError,AttributeError):
            state['source_quality']='unknown'
            store(db,state,state['reviewed_by']);return state
        if incoming<previous:
            # Multiple clients can finish HA reads in a different order. Do
            # not compare an older response against the newer counter.
            state['source_quality']='unknown'
            store(db,state,state['reviewed_by']);return state
        if incoming==previous and reading['value']!=state.get('observed_counter'):
            if not state.get('uncertain'):
                state.update(uncertain=True,uncertain_since=state['observed_at'],revision=str(uuid4()))
            state['source_quality']='unknown'
            store(db,state,state['reviewed_by']);return state
    generation=reading.get('generation')
    if reading.get('entity_id')!=state.get('entity_id'):
        generation='rebound:'+str(reading.get('entity_id'))
    before=state['confirmed_liters'];was_uncertain=state.get('uncertain')
    updated=counter_update(state,reading['value'],generation)
    if updated.get('uncertain') and not was_uncertain:
        updated['uncertain_since']=state.get('observed_at') or datetime.now(timezone.utc).isoformat()
        updated['revision']=str(uuid4())
    updated['observed_at']=reading.get('observed_at')
    updated['observed_counter']=reading['value']
    update_asset_baselines(db,updated)
    store(db,updated,state['reviewed_by'])
    return updated

def current_reading(db):
    from main import ha_request
    from readings import normalize
    setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
    binding=setting['value'].get('household_usage',{}) if setting else {}
    import re
    entity=binding.get('entity_id','')
    if not re.fullmatch(r'sensor\.[a-z0-9_]+',entity):raise HTTPException(409,'Bind and verify the actual household usage sensor first')
    raw=ha_request('states/'+entity)
    result=normalize(raw,datetime.now(timezone.utc),binding.get('freshness_seconds'))
    result=normalize_usage(result,raw)
    result['entity_id']=entity
    if not reading_valid(result):raise HTTPException(409,'Fresh cumulative liter reading required; no baseline inferred')
    return result

def refresh_household_meter():
    """Poll only an already-reviewed source; never activates or rebases it."""
    from readings import read_bindings
    with database() as db:
        state=load(db)
        if not state.get('active'):return
        row=db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
        bindings=row['value'] if row and isinstance(row['value'],dict) else {}
    reading=read_bindings(bindings,['household_usage'])['household_usage']
    with database() as db:observe(db,reading)

def normalize_usage(result,raw):
    import math
    result=dict(result)
    attrs=raw.get('attributes') if isinstance(raw,dict) else None
    result['generation']=attrs.get('last_reset') if isinstance(attrs,dict) else None
    state_class=attrs.get('state_class') if isinstance(attrs,dict) else None
    if state_class is not None and state_class not in ('total','total_increasing'):
        result.update(value=None,fresh_semantics_conflict=result.get('quality')=='fresh',quality='unknown',reason='Entity ระบุชนิดข้อมูลที่ไม่ใช่ตัวนับสะสม กรุณาตรวจมิเตอร์')
        return result
    try:
        if isinstance(result.get('value'),bool):raise ValueError()
        value=float(result['value']);unit=result.get('unit')
        if unit in ('m³','m3'):value*=1000;unit='L'
        if not math.isfinite(value) or value<0 or unit!='L':raise ValueError()
        result.update(value=value,unit=unit)
    except (ValueError,TypeError,OverflowError):result.update(value=None,quality='unknown',reason='ต้องเป็นตัวนับปริมาตรสะสมหน่วยลิตรจากมิเตอร์ที่ตรวจตำแหน่งแล้ว')
    return result

@router.get('')
def meter_status(user:SignedIn):
    with database() as db:return load(db)

class Review(BaseModel):
    model_config=ConfigDict(extra='forbid')
    reauth_token:str
    confirm_position:StrictBool
    reason:str=Field(min_length=1,max_length=2000)
    expected_revision:UUID|None=None

def review_meter(body,admin,rebase):
    if body.confirm_position is not True:raise HTTPException(422,'Meter position confirmation required')
    if not body.reason.strip():raise HTTPException(422,'Meter review reason required')
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        db.execute('SELECT pg_advisory_xact_lock(60415005)')
        before=load(db)
        if rebase:
            if not before.get('active') or not before.get('uncertain') or str(body.expected_revision)!=before.get('revision'):raise HTTPException(409,'Review the current uncertain meter revision first')
        elif before.get('active'):raise HTTPException(409,'Meter is already active; never reset confirmed usage by activating again')
        reading=current_reading(db);now=datetime.now(timezone.utc).isoformat()
        state={**before,'active':True,'revision':str(uuid4()),'entity_id':reading['entity_id'],'last_counter':reading['value'],'observed_counter':reading['value'],'calibration':reading.get('generation'),'observed_at':reading['observed_at'],'source_quality':'fresh','uncertain':False,'reviewed_by':admin['id'],'reviewed_at':now,'review_reason':body.reason,'water_scope':SCOPE}
        if rebase:
            state['uncertain_intervals']=[*before.get('uncertain_intervals',[]),{'from':before.get('uncertain_since'),'until':now,'confirmed_liters_preserved':before['confirmed_liters'],'reason':body.reason,'reviewed_by':admin['id']}]
        else:state.update(confirmed_liters=0,uncertain_intervals=[],activated_at=now,asset_baselines={})
        update_asset_baselines(db,state)
        store(db,state,admin['id'])
        audit(db,admin,None,'filter_meter_rebased' if rebase else 'filter_meter_activated',before,state,body.reason)
        return state

@router.post('/activate')
def activate(body:Review,admin:Admin):return review_meter(body,admin,False)
@router.post('/rebase')
def rebase(body:Review,admin:Admin):return review_meter(body,admin,True)

def asset_volume(db,asset,change_id):
    state=load(db)
    if asset not in ASSETS or not state.get('active'):return None
    baseline=state.get('asset_baselines',{}).get(asset,{}).get(change_id or 'existing')
    if baseline is None:return {'confirmed_liters':None,'volume_uncertain':True,'volume_history_complete':False,'water_scope':SCOPE}
    from policies import timestamp
    row=db.execute('SELECT actual_at FROM flowsync_app.records WHERE id=%s AND NOT cancelled',(change_id,)).fetchone() if change_id else None
    try:
        started=timestamp(baseline.get('started_at'))
        changed=timestamp(row['actual_at']) if row else None
        if change_id and (changed is None or changed>started or changed>datetime.now(timezone.utc) or timestamp(baseline.get('source_observed_at'))<changed):
            raise ValueError()
    except (ValueError,TypeError,AttributeError,OverflowError):
        return {'confirmed_liters':None,'volume_uncertain':True,'volume_history_complete':False,'water_scope':SCOPE}
    uncertain=bool(state.get('uncertain',False))
    intervals=state.get('uncertain_intervals',[])
    if intervals:
        # An interval is irrelevant only when the confirmed replacement and
        # its partial counter baseline both postdate the interval's end.
        # A missing, malformed or backdated record stays conservative.
        try:
            if changed is None:raise ValueError()
            for interval in intervals:
                start=timestamp(interval.get('from'));end=timestamp(interval.get('until'))
                if start>end or changed<=end or started<=end:
                    uncertain=True;break
        except (ValueError,TypeError,AttributeError,OverflowError):
            uncertain=True
    return {'confirmed_liters':max(0,state['confirmed_liters']-baseline['counter_total']),'volume_uncertain':uncertain,'volume_history_complete':False,'meter_revision':state['revision'],'water_scope':SCOPE,'meter_source_quality':state.get('source_quality','unknown')}

@router.post('/mark-uncertain')
def mark_uncertain(body:Review,admin:Admin):
    if body.confirm_position is not True:raise HTTPException(422,'Meter position confirmation required')
    if not body.reason.strip():raise HTTPException(422,'Calibration review reason required')
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        db.execute('SELECT pg_advisory_xact_lock(60415005)')
        before=load(db)
        if not before.get('active'):raise HTTPException(409,'Meter is not active')
        state={**before,'uncertain':True,'uncertain_since':before.get('uncertain_since') if before.get('uncertain') else before.get('observed_at'),'revision':str(uuid4()),'uncertainty_reason':body.reason}
        store(db,state,admin['id'])
        audit(db,admin,None,'filter_meter_calibration_uncertain',before,state,body.reason)
        return state
