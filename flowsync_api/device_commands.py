"""Device commands: a fixed list of actions, checked again on every request.

Nothing here retries, queues or repeats a command. A result that cannot be read
is "unknown", and a switch that changed is never proof that water moved.
"""
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
from typing import Literal
from urllib.error import HTTPError,URLError
from urllib.request import Request,urlopen
from uuid import UUID,uuid4

from fastapi import APIRouter,HTTPException
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime,BaseModel,ConfigDict,StrictBool

from accounts import Admin,SignedIn,database
from policies import timestamp
from settings import read_options

router=APIRouter(prefix='/api/v1',tags=['Device control'])
logger=logging.getLogger('uvicorn.error')

RESULT_SECONDS=15   # after this an unanswered command is unknown
SEEN_SECONDS=60     # a start must follow a screen the person has just seen
BOARD_SECONDS=180   # the tank board reports its WiFi signal about every minute

TRANSFER='switch.esp32_tank_2000l_ssr_1'
HOUSE='switch.esp32_tank_small_pump_ssr'
LOWER='binary_sensor.esp32_tank_small_tank_water_level_1'
UPPER='binary_sensor.esp32_tank_small_tank_water_level_2'
TANK_BOARD='sensor.esp32_tank_small_wifi_signal'
STOPS_WHEN_FULL='automation.pidkaaretimnmaa'
STOPS_AFTER_20_MINUTES='automation.pidpam_1_5niwemuue_epidekin20naathii'
STOPS_WHEN_DRY='automation.pidpam_emuue_nmaahmdaethngkh'
_WATER='watersystem_a402cd76b144_'
STOP_BUTTON='button.'+_WATER+'hyudphlitnmaathanthii'
STOPPED='switch.'+_WATER+'hyudphlitnmaa'
OUTPUTS=tuple('binary_sensor.'+_WATER+name for name in (
    'pambaadaalchamemis_1_5_niw_1hp_thmaangaan','pamh_yokhng_1_niw_1hp_thmaangaan',
    'pamodssaarsm_thmaangaan','pamodskhl_riin_thmaangaan',
    'ochlin_ydetimthangsaarsm_thmaangaan','ochlin_ydetimthangkhl_riin_thmaangaan','khmaasangedinm_et_rkwnsaar'))
# Firmware 3.1.0 reports which commands it takes and answers each one by its ID.
MODE='sensor.'+_WATER+'flowsync_mode'
RESULT='sensor.'+_WATER+'flowsync_result'
COMMAND_TOPIC='natanon/watersys/A402CD76B144/flowsync/set'
COMMAND_SECONDS=20  # the controller refuses anything older, or more than 30 seconds ahead
WATCHED=(TRANSFER,HOUSE,LOWER,UPPER,TANK_BOARD,STOPS_WHEN_FULL,STOPS_AFTER_20_MINUTES,STOPS_WHEN_DRY,STOP_BUTTON,STOPPED,MODE,RESULT,*OUTPUTS)

# The only calls this service can make to Home Assistant: (device, starts something, domain, service, entity, wanted state).
ACTIONS={
    'stop_production':('production',False,'button','press',STOP_BUTTON,None),
    'transfer_on':('transfer',True,'switch','turn_on',TRANSFER,'on'),
    'transfer_off':('transfer',False,'switch','turn_off',TRANSFER,'off'),
    'house_on':('house',True,'switch','turn_on',HOUSE,'on'),
    'house_off':('house',False,'switch','turn_off',HOUSE,'off'),
}
# Commands the controller itself checks again, with the longest run each may ask for (0 = no duration).
FIRMWARE={'start_production':0,'manual_borehole':240,'manual_centrifugal':240,'manual_alum':60,'manual_chlorine':60,'manual_mixer':240,'stop_manual':0}
WAIT_FIRMWARE='รอ firmware ใหม่ของตู้ควบคุม'
FINAL={'confirmed','mismatch','unknown','rejected'}


class DeviceCommand(BaseModel):
    model_config=ConfigDict(extra='forbid')
    request_id:UUID
    action:str
    confirm:Literal[True]
    # When the person last saw the state this command is based on.
    seen_at:AwareDatetime
    on_site:StrictBool=False
    max_seconds:int|None=None


def target(action):
    """(device, whether it starts something)."""
    if action in FIRMWARE:return 'production',action!='stop_manual'
    return ACTIONS[action][:2]

def installed():
    """Set by the owner in the add-on form. Off means nothing is ever sent."""
    try:return read_options().get('device_control_enabled') is True
    except HTTPException:return False

def policy(db):
    row=db.execute("SELECT value FROM flowsync_app.settings WHERE key='device_control'").fetchone()
    return row['value'] if row and isinstance(row['value'],dict) else {}

def allowed(rules,action):
    actions=rules.get('actions')
    return isinstance(actions,dict) and actions.get(action) is True

def commands_enabled(db):
    return installed() and any(allowed(policy(db),action) for action in (*ACTIONS,*FIRMWARE))


def snapshot():
    from main import ha_request
    def read(entity):
        try:state=ha_request('states/'+entity)
        except HTTPException:return entity,None
        # A button never pressed, or a result never sent, reports "unknown" and still works.
        bad={'unavailable'} if entity in (STOP_BUTTON,RESULT) else {'unknown','unavailable'}
        if not isinstance(state,dict) or not isinstance(state.get('state'),str) or state['state'] in bad:return entity,None
        found={'state':state['state'],'changed_at':state.get('last_changed'),'reported_at':state.get('last_reported') or state.get('last_updated')}
        if entity==RESULT:
            attributes=state.get('attributes') if isinstance(state.get('attributes'),dict) else {}
            found['reply']={key:attributes.get(key) for key in ('id','status','reason')}
        return entity,found
    with ThreadPoolExecutor(max_workers=6) as pool:return dict(pool.map(read,WATCHED))

def tank_level(db):
    from readings import read_bindings
    row=db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
    reading=read_bindings(row['value'] if row else {},['tank2000'])['tank2000']
    return reading.get('value') if reading.get('quality')=='fresh' else None

def value(states,entity):
    found=states.get(entity)
    return found['state'] if found else None

def board_alive(states,now):
    seen=states.get(TANK_BOARD)
    try:return seen is not None and -5<=(now-timestamp(seen['reported_at'])).total_seconds()<=BOARD_SECONDS
    except (ValueError,TypeError,AttributeError):return False

def blockers(action,states,level,rules,now):
    """Why an action must wait. Stopping has no conditions beyond something being there to hear it."""
    if action in FIRMWARE:return controller_blockers(action,states,rules)
    if not ACTIONS[action][1]:return []
    reasons=[]
    if rules.get('enabled') is not True:reasons.append('ผู้ดูแลปิดการสั่งเปิดอุปกรณ์อยู่')
    current=value(states,ACTIONS[action][4])
    if current=='on':reasons.append('เปิดอยู่แล้ว')
    elif current!='off':reasons.append('อ่านสถานะปั๊มไม่ได้')
    if not board_alive(states,now):reasons.append('บอร์ดวัดถัง 500 ลิตรไม่ส่งข้อมูล จึงไม่รู้ระดับน้ำจริง')
    lower,upper=value(states,LOWER),value(states,UPPER)
    if lower not in ('on','off') or upper not in ('on','off'):reasons.append('อ่านระดับถัง 500 ลิตรไม่ครบ')
    elif upper=='on' and lower=='off':reasons.append('เซนเซอร์ถัง 500 ลิตรขัดกัน ต้องตรวจหน้างาน')
    if action=='transfer_on':
        if upper=='on':reasons.append('ถัง 500 ลิตรถึงจุดบนแล้ว เปิดต่ออาจล้น')
        minimum=rules.get('min_tank2000_percent')
        if type(minimum) not in (int,float):reasons.append('ผู้ดูแลยังไม่ตั้งระดับต่ำสุดของถัง 2,000 ลิตร')
        elif level is None:reasons.append('อ่านระดับถัง 2,000 ลิตรไม่ได้')
        elif level<=minimum:reasons.append(f'ถัง 2,000 ลิตรเหลือ {level:g}% ต้องมากกว่า {minimum:g}%')
        if value(states,STOPS_WHEN_FULL)!='on':reasons.append('ระบบปิดเมื่อถังเต็มใน Home Assistant ไม่ทำงาน')
        if value(states,STOPS_AFTER_20_MINUTES)!='on':reasons.append('ระบบตัดเมื่อครบ 20 นาทีใน Home Assistant ไม่ทำงาน')
    if action=='house_on':
        if lower=='off':reasons.append('ถัง 500 ลิตรต่ำกว่าจุดล่าง ปั๊มอาจเดินแห้ง')
        if value(states,STOPS_WHEN_DRY)!='on':reasons.append('ระบบปิดเมื่อน้ำหมดใน Home Assistant ไม่ทำงาน')
    return reasons

def controller_blockers(action,states,rules):
    mode=value(states,MODE)
    if mode not in ('off','stop_only','on'):return [WAIT_FIRMWARE]
    if action=='stop_manual':return []
    reasons=[]
    if rules.get('enabled') is not True:reasons.append('ผู้ดูแลปิดการสั่งเปิดอุปกรณ์อยู่')
    if mode=='off':reasons.append('ตู้ควบคุมยังปิดการรับคำสั่งจากแอป')
    if mode=='stop_only':reasons.append('ตู้ควบคุมยังเฝ้าปุ่มหยุดฉุกเฉินไม่ได้ จึงไม่รับคำสั่งเปิด')
    if value(states,STOPPED)!='on':reasons.append('ต้องหยุดผลิตน้ำก่อน')
    if any(value(states,o)!='off' for o in OUTPUTS):reasons.append('มีอุปกรณ์ในตู้ทำงานอยู่ หรืออ่านสถานะไม่ครบ')
    return reasons

def reply(states,command_id):
    """The controller's answer to this command, never to an earlier one."""
    answer=(states.get(RESULT) or {}).get('reply') or {}
    return answer if answer.get('id')==str(command_id) else {}

def outcome(action,states,command_id):
    """True when what was asked for is reported, False when it is not, None when unreadable."""
    if action in FIRMWARE:
        answer=reply(states,command_id);status=answer.get('status')
        if status=='rejected':return False
        if action=='stop_manual':return True if status=='accepted' else None
        if action=='start_production':
            if status!='accepted' or value(states,STOPPED) is None:return None
            return value(states,STOPPED)=='off'
        if status=='output_on':return True
        # A run that ended before anyone looked still happened only if it ran its time.
        if status=='output_off':return answer.get('reason')=='time'
        return None
    if action=='stop_production':
        parts=[value(states,STOPPED),*(value(states,o) for o in OUTPUTS)]
        if None in parts:return None
        return parts[0]=='on' and all(part=='off' for part in parts[1:])
    current=value(states,ACTIONS[action][4])
    return None if current is None else current==ACTIONS[action][5]

def evidence(action,states):
    if action in FIRMWARE:entities=(RESULT,STOPPED,*OUTPUTS)
    else:entities=(STOPPED,*OUTPUTS) if action=='stop_production' else (ACTIONS[action][4],)
    return {entity:states.get(entity) for entity in entities}


def transmit(action,command_id,max_seconds=None):
    """The single place that writes to Home Assistant. Returns 'accepted', 'rejected' or None when it cannot tell."""
    if action in FIRMWARE:
        command={'v':1,'id':str(command_id),'action':action,'exp':int(time.time())+COMMAND_SECONDS}
        if max_seconds:command['max_s']=max_seconds
        domain,service,body='mqtt','publish',{'topic':COMMAND_TOPIC,'payload':json.dumps(command,separators=(',',':')),'qos':1,'retain':False}
    else:
        _,_,domain,service,entity,_=ACTIONS[action]
        body={'entity_id':entity}
    token=os.getenv('SUPERVISOR_TOKEN')
    if not token:return 'rejected'
    request=Request(f'http://supervisor/core/api/services/{domain}/{service}',data=json.dumps(body).encode(),
        headers={'Authorization':f'Bearer {token}','Content-Type':'application/json'},method='POST')
    try:
        with urlopen(request,timeout=5) as response:response.read()
        return 'accepted'
    except HTTPError as error:
        logger.warning('Device command %s answered HTTP %s',action,error.code)
        return 'rejected' if 400<=error.code<500 else None
    except (OSError,URLError):
        logger.warning('Device command %s had no answer',action)
        return None


def event(db,command_id,name,detail):
    db.execute('INSERT INTO flowsync_app.device_command_events(id,command_id,event,detail) VALUES(%s,%s,%s,%s)',(uuid4(),command_id,name,Jsonb(detail)))

def advance(db,row,status,detail,*,final=False):
    """Move a command once; a second reader that lost the race changes nothing."""
    changed=db.execute('UPDATE flowsync_app.device_commands SET status=%s,observed=%s,resolved_at=CASE WHEN %s THEN now() ELSE resolved_at END WHERE id=%s AND status=%s RETURNING *',
        (status,Jsonb(detail),final,row['id'],row['status'])).fetchone()
    if not changed:return db.execute('SELECT * FROM flowsync_app.device_commands WHERE id=%s',(row['id'],)).fetchone()
    event(db,row['id'],status,detail)
    return changed

def settle(db,row,states,now):
    # States read before the command was sent say nothing about its result.
    if row['created_at']>now:return row
    if row['status'] in FINAL:
        # Late evidence is kept, but it never turns an unknown result into a success.
        if row['status']=='unknown' and outcome(row['action'],states,row['id']) is True and now-row['deadline_at']<timedelta(minutes=5) and not db.execute("SELECT 1 FROM flowsync_app.device_command_events WHERE command_id=%s AND event='late_evidence'",(row['id'],)).fetchone():
            event(db,row['id'],'late_evidence',evidence(row['action'],states))
        return row
    answer=reply(states,row['id']) if row['action'] in FIRMWARE else {}
    if answer.get('status')=='rejected':return advance(db,row,'rejected',{'reason':str(answer.get('reason') or '')[:40]},final=True)
    result=outcome(row['action'],states,row['id'])
    if result is True:return advance(db,row,'confirmed',evidence(row['action'],states),final=True)
    if now<row['deadline_at']:return row
    return advance(db,row,'mismatch' if result is False else 'unknown',evidence(row['action'],states),final=True)

def public(row,user=None):
    return {'id':str(row['id']),'device':row['device'],'action':row['action'],'status':row['status'],'actor':row.get('actor') or (user or {}).get('email'),
        'reason':(row.get('observed') or {}).get('reason'),
        'created_at':row['created_at'],'deadline_at':row['deadline_at'],'resolved_at':row['resolved_at'],'physical_result_confirmed':False}

def ready(db):
    if not db.execute("SELECT to_regclass('flowsync_app.device_commands') AS found").fetchone()['found']:
        raise HTTPException(503,'ฐานข้อมูลยังไม่ได้เตรียมสำหรับการสั่งอุปกรณ์')


@router.get('/device-controls')
def device_controls(user:SignedIn):
    now=datetime.now(timezone.utc)
    states=snapshot()
    with database() as db:
        ready(db)
        rules=policy(db);on=installed()
        level=tank_level(db) if on else None
        rows=db.execute('SELECT c.*,u.email AS actor FROM flowsync_app.device_commands c JOIN flowsync_app.users u ON u.id=c.user_id ORDER BY c.created_at DESC LIMIT 20').fetchall()
        recent=[{**settle(db,row,states,now),'actor':row['actor']} for row in rows]
    actions={}
    for action in (*ACTIONS,*FIRMWARE):
        device,starts=target(action)
        reasons=['เจ้าของระบบยังไม่เปิดการสั่งอุปกรณ์'] if not on else ['ผู้ดูแลยังไม่เปิดคำสั่งนี้'] if not allowed(rules,action) else blockers(action,states,level,rules,now)
        # Say that the controller cannot take it at all before saying that nobody switched it on.
        if action in FIRMWARE and value(states,MODE) not in ('off','stop_only','on'):reasons=[WAIT_FIRMWARE]
        actions[action]={'device':device,'starts':starts,'available':not reasons,'reasons':reasons}
        if action in FIRMWARE:actions[action].update(max_seconds=FIRMWARE[action],needs_on_site=starts)
    stopped=value(states,STOPPED);running=[value(states,o) for o in OUTPUTS]
    return {
        'as_of':now,'enabled':on and rules.get('enabled') is True,'result_seconds':RESULT_SECONDS,'actions':actions,
        'devices':{
            'transfer':states.get(TRANSFER) or {'state':None},
            'house':states.get(HOUSE) or {'state':None},
            # Stopped needs both the stop mode and every output reported off.
            'production':{'state':None if stopped is None or None in running else 'stopped' if stopped=='on' and set(running)=={'off'} else 'stopping' if stopped=='on' else 'running' if 'on' in running else 'ready','changed_at':(states.get(STOPPED) or {}).get('changed_at')},
        },
        'recent':[public(row) for row in recent],
    }


def take_turn(db,device,wait):
    """One command per device at a time. A stop waits briefly, then goes anyway."""
    deadline=time.monotonic()+wait
    while True:
        if db.execute('SELECT pg_try_advisory_xact_lock(60415030,hashtext(%s)) AS mine',(device,)).fetchone()['mine']:return True
        if time.monotonic()>=deadline:return False
        time.sleep(.1)

@router.post('/device-commands',status_code=202)
def device_command(body:DeviceCommand,user:SignedIn):
    if body.action not in ACTIONS and body.action not in FIRMWARE:raise HTTPException(422,'Unknown device action')
    limit=FIRMWARE.get(body.action,0)
    if (body.max_seconds is None)!=(limit==0) or (limit and not 1<=body.max_seconds<=limit):raise HTTPException(422,'Run time is missing, not allowed or too long')
    if not installed():raise HTTPException(423,'เจ้าของระบบยังไม่เปิดการสั่งอุปกรณ์')
    device,starts=target(body.action)
    from business import audit
    with database() as turn:
        ready(turn)
        mine=take_turn(turn,device,0 if starts else 2)
        previous=turn.execute('SELECT * FROM flowsync_app.device_commands WHERE id=%s',(body.request_id,)).fetchone()
        if previous:
            if previous['user_id']!=user['id'] or previous['action']!=body.action:raise HTTPException(409,'This request ID belongs to another command')
            return public(previous,user)
        if starts and not mine:raise HTTPException(409,'มีคนกำลังสั่งอุปกรณ์นี้อยู่')
        rules=policy(turn)
        if not allowed(rules,body.action):raise HTTPException(423,'ผู้ดูแลยังไม่เปิดคำสั่งนี้')
        now=datetime.now(timezone.utc)
        checks={'on_site':body.on_site,'seen_at':body.seen_at.isoformat(),'max_seconds':body.max_seconds}
        if body.action=='stop_manual' and controller_blockers(body.action,snapshot(),rules):raise HTTPException(423,WAIT_FIRMWARE)
        if starts:
            if body.action in FIRMWARE and not body.on_site:raise HTTPException(409,'ต้องยืนยันว่ามีคนอยู่หน้างาน')
            age=(now-body.seen_at).total_seconds()
            if not -5<=age<=SEEN_SECONDS:raise HTTPException(409,'ข้อมูลบนจอเก่าเกินไป อ่านสถานะใหม่ก่อนสั่ง')
            if turn.execute("SELECT 1 FROM flowsync_app.device_commands WHERE device=%s AND status IN ('sent','accepted') AND deadline_at>now()",(device,)).fetchone():raise HTTPException(409,'คำสั่งก่อนหน้ายังรอผลอยู่')
            states=snapshot();level=tank_level(turn)
            reasons=blockers(body.action,states,level,rules,datetime.now(timezone.utc))
            if reasons:raise HTTPException(409,{'code':'blocked','reasons':reasons})
            checks.update(states=states,tank2000_percent=level,rules={k:rules.get(k) for k in ('enabled','min_tank2000_percent','_version')})
        # Evidence is committed before anything is sent, so a crash leaves a trace.
        with database() as db:
            row=db.execute("INSERT INTO flowsync_app.device_commands(id,user_id,device,action,status,checks,deadline_at) VALUES(%s,%s,%s,%s,'sent',%s,clock_timestamp()+make_interval(secs=>%s)) ON CONFLICT(id) DO NOTHING RETURNING *",
                (body.request_id,user['id'],device,body.action,Jsonb(checks),RESULT_SECONDS)).fetchone()
            if not row:raise HTTPException(409,'This command was already received')
            event(db,row['id'],'sent',{})
            audit(db,user,None,'device_command_sent',None,{'command_id':str(row['id']),'action':body.action})
        answer=transmit(body.action,body.request_id,body.max_seconds)
        if answer:
            with database() as db:row=advance(db,row,answer,{},final=answer=='rejected')
        return public(row,user)

@router.get('/device-commands/{command_id}')
def command_result(command_id:UUID,user:SignedIn):
    now=datetime.now(timezone.utc)
    states=snapshot()
    with database() as db:
        ready(db)
        row=db.execute('SELECT c.*,u.email AS actor FROM flowsync_app.device_commands c JOIN flowsync_app.users u ON u.id=c.user_id WHERE c.id=%s',(command_id,)).fetchone()
        if not row:raise HTTPException(404,'Command not found')
        return public({**settle(db,row,states,now),'actor':row['actor']})

@router.post('/device-controls/disable')
def disable_starts(admin:Admin):
    """Immediate: blocks every start. Stopping stays possible. Turning it back on needs a reviewed setting."""
    from business import audit
    with database() as db:
        prior=db.execute("SELECT value FROM flowsync_app.settings WHERE key='device_control' FOR UPDATE").fetchone()
        before=prior['value'] if prior else {}
        after={**before,'enabled':False,'_version':str(uuid4())}
        db.execute('INSERT INTO flowsync_app.setting_versions(id,key,value,updated_by) VALUES(%s,%s,%s,%s)',(UUID(after['_version']),'device_control',Jsonb(after),admin['id']))
        db.execute("INSERT INTO flowsync_app.settings(key,value,updated_by) VALUES('device_control',%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_by=excluded.updated_by,updated_at=now()",(Jsonb(after),admin['id']))
        audit(db,admin,None,'device_control_disabled',before or None,after)
    return {'enabled':False}
