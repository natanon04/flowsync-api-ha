"""Read-only HA bindings, with explicit availability and freshness."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import re
import math
from fastapi import APIRouter,HTTPException
from accounts import SignedIn,database
from policies import timestamp
from setting_validation import SWITCH_ROLES
router=APIRouter(prefix='/api/v1',tags=['Read-only system'])

# Pump roles that may be bound to a switch. State is only ever read, never commanded.
PUMP_ROLES=('alum_pump_running','chlorine_pump_running','soda_pump_running',*SWITCH_ROLES)

def tank500(upper,lower):
    if upper is None or lower is None or (upper and not lower):return {'quality':'unknown','level':None,'upper':upper,'lower':lower,'reason':'สัญญาณไม่ครบหรือขัดกัน'}
    return {'quality':'fresh','level':'above_upper' if upper else 'between' if lower else 'below_lower','upper':upper,'lower':lower}

def normalize(state,now,max_age):
    if not isinstance(state,dict):return {'value':None,'observed_at':None,'unit':None,'quality':'unknown','reason':'ข้อมูลจาก HA ผิดรูปแบบ'}
    value=state.get('state')
    observed=state.get('last_updated')
    attributes=state.get('attributes')
    if not isinstance(attributes,dict):return {'value':None,'observed_at':observed,'unit':None,'quality':'unknown','reason':'ข้อมูลจาก HA ผิดรูปแบบ'}
    result={'value':value,'observed_at':observed,'unit':attributes.get('unit_of_measurement'),'quality':'unknown'}
    if value in (None,'unknown','unavailable'):
        result.update(value=None,reason='ไม่มีสัญญาณที่ใช้ได้');return result
    try:valid_age=type(max_age) in (int,float) and math.isfinite(max_age) and max_age>0
    except OverflowError:valid_age=False
    if not valid_age:result['reason']='ยังไม่ตั้งเกณฑ์ความสดที่ใช้ได้';return result
    try:age=(now-timestamp(observed)).total_seconds()
    except (ValueError,TypeError,AttributeError):result['reason']='เวลาแหล่งข้อมูลไม่ถูกต้อง';return result
    result.update(age_seconds=age,quality='fresh' if 0<=age<=max_age else 'stale')
    return result

def heartbeat(ha_request,binding):
    entity=binding['heartbeat_entity']
    if not isinstance(entity,str) or not re.fullmatch(r'sensor\.[a-z0-9_]+',entity):return {'quality':'unknown','reason':'การผูกชีพจรบอร์ดผิดรูปแบบ'}
    beat=ha_request(f'states/{entity}')
    if not isinstance(beat,dict):return {'quality':'unknown','reason':'ข้อมูลชีพจรบอร์ดผิดรูปแบบ'}
    checked=normalize({**beat,'last_updated':beat.get('last_reported') or beat.get('last_updated')},datetime.now(timezone.utc),binding.get('freshness_seconds'))
    result={'quality':checked['quality'],'heartbeat_at':checked['observed_at']}
    if checked.get('age_seconds') is not None:result['age_seconds']=checked['age_seconds']
    if checked['quality']!='fresh':result['reason']='บอร์ดไม่ส่งข้อมูลตามเวลา'
    return result

def read_bindings(bindings,roles):
    from main import ha_request
    def read(role):
        b=bindings.get(role,{})
        if not isinstance(b,dict):return {'value':None,'quality':'unknown','reason':'การผูก Entity ผิดรูปแบบ'}
        entity=b.get('entity_id','')
        if not isinstance(entity,str) or not re.fullmatch(r'(?:sensor|binary_sensor|switch)\.[a-z0-9_]+',entity) or (entity.startswith('switch.') and role not in SWITCH_ROLES):return {'value':None,'quality':'unknown','reason':'ยังไม่ผูก Entity ที่ตรวจชนิดแล้ว'}
        if role.startswith('tank500') and not entity.startswith('binary_sensor.'):
            return {'value':None,'quality':'unknown','entity_id':entity,'reason':'จุดวัดถัง 500 ลิตรต้องเป็น binary_sensor'}
        try:
            state=ha_request(f'states/{entity}')
            data=normalize(state,datetime.now(timezone.utc),b.get('freshness_seconds'))
            data['entity_id']=entity
            # On/off signals only speak when they change. A sensor on the same board
            # that reports all the time shows whether the board is still there.
            if b.get('heartbeat_entity') and data['value'] in ('on','off'):data.update(heartbeat(ha_request,b))
            if role=='tank2000' and data['value'] is not None:
                try:
                    if isinstance(data['value'],bool):raise ValueError()
                    n=float(data['value'])
                    if data.get('unit')!='%' or not 0<=n<=100:raise ValueError()
                    data['value']=n
                except (ValueError,TypeError,OverflowError):data.update(value=None,quality='unknown',reason='ต้องเป็นเปอร์เซ็นต์จาก Entity ที่ตรวจแล้ว')
            elif role.startswith('tank500'):
                data['wet']=None
                if data['quality']=='fresh' and b.get('wet_state') in ('on','off') and data['value'] in ('on','off'):
                    data['wet']=data['value']==b['wet_state']
            elif role=='household_usage':
                from filter_meter import normalize_usage
                data=normalize_usage(data,state)
            elif role.endswith('_empty'):
                data['empty']=None
                if data['quality']=='fresh' and b.get('empty_state') in ('on','off') and data['value'] in ('on','off'):
                    data['empty']=data['value']==b['empty_state']
            elif role in ('sensor_fault_lockout',*PUMP_ROLES):
                data['active']=data['value']=='on' if data['quality']=='fresh' and data['value'] in ('on','off') else None
                if role in PUMP_ROLES:
                    data['changed_at']=state.get('last_changed')
                    for limit in ('max_on_minutes','no_rise_minutes'):
                        if type(b.get(limit)) in (int,float):data[limit]=b[limit]
            return data
        except HTTPException:return {'value':None,'quality':'unknown','entity_id':entity,'reason':'อ่าน HA ไม่สำเร็จ'}
    with ThreadPoolExecutor(max_workers=3) as pool:readings=dict(zip(roles,pool.map(read,roles)))
    return readings

@router.get('/system-readings')
def system_readings(user:SignedIn):
    with database() as db:
        setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
    bindings=setting['value'] if setting else {}
    roles=['tank2000','tank500_upper','tank500_lower','alum_empty','chlorine_empty','soda_empty','household_usage','controller_status','sensor_fault_lockout',*PUMP_ROLES]
    readings=read_bindings(bindings,roles)
    from filter_meter import observe
    from device_commands import commands_enabled
    with database() as db:
        observe(db,readings['household_usage'])
        enabled=commands_enabled(db)
    readings['tank500']=tank500(readings['tank500_upper'].get('wet'),readings['tank500_lower'].get('wet'))
    return {'readings':readings,'received_at':datetime.now(timezone.utc),'commands_enabled':enabled}
