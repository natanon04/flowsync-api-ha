"""Read-only HA bindings, with explicit availability and freshness."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import re
import math
from fastapi import APIRouter,HTTPException
from accounts import SignedIn,database
from policies import timestamp
router=APIRouter(prefix='/api/v1',tags=['Read-only system'])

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

def read_bindings(bindings,roles):
    from main import ha_request
    def read(role):
        b=bindings.get(role,{})
        if not isinstance(b,dict):return {'value':None,'quality':'unknown','reason':'การผูก Entity ผิดรูปแบบ'}
        entity=b.get('entity_id','')
        if not isinstance(entity,str) or not re.fullmatch(r'(?:sensor|binary_sensor)\.[a-z0-9_]+',entity):return {'value':None,'quality':'unknown','reason':'ยังไม่ผูก Entity ที่ตรวจชนิดแล้ว'}
        if role.startswith('tank500') and not entity.startswith('binary_sensor.'):
            return {'value':None,'quality':'unknown','entity_id':entity,'reason':'จุดวัดถัง 500 ลิตรต้องเป็น binary_sensor'}
        try:
            state=ha_request(f'states/{entity}')
            data=normalize(state,datetime.now(timezone.utc),b.get('freshness_seconds'))
            data['entity_id']=entity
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
            elif role in ('sensor_fault_lockout','alum_pump_running','chlorine_pump_running','soda_pump_running'):
                data['active']=data['value']=='on' if data['quality']=='fresh' and data['value'] in ('on','off') else None
            return data
        except HTTPException:return {'value':None,'quality':'unknown','entity_id':entity,'reason':'อ่าน HA ไม่สำเร็จ'}
    with ThreadPoolExecutor(max_workers=3) as pool:readings=dict(zip(roles,pool.map(read,roles)))
    return readings

@router.get('/system-readings')
def system_readings(user:SignedIn):
    with database() as db:
        setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
    bindings=setting['value'] if setting else {}
    roles=['tank2000','tank500_upper','tank500_lower','alum_empty','chlorine_empty','soda_empty','household_usage','controller_status','sensor_fault_lockout','alum_pump_running','chlorine_pump_running','soda_pump_running']
    readings=read_bindings(bindings,roles)
    from filter_meter import observe
    with database() as db:observe(db,readings['household_usage'])
    readings['tank500']=tank500(readings['tank500_upper'].get('wet'),readings['tank500_lower'].get('wet'))
    return {'readings':readings,'received_at':datetime.now(timezone.utc),'commands_enabled':False}
