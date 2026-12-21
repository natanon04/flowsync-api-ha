"""Read-only due work, derived from confirmed completions; never starts commands."""
from datetime import datetime,timedelta,timezone
from policies import timestamp

def due_item(key,days,last,now):
    if not days:return {'key':key,'status':'unconfigured','due_at':None,'last_completed_at':last}
    if last is None:
        try:now+timedelta(days=days)
        except (OverflowError,ValueError,TypeError):return {'key':key,'status':'unknown','due_at':None,'last_completed_at':None,'reason':'คำนวณวันครบกำหนดไม่ได้ กรุณาตรวจรอบที่ตั้งไว้ และยังไม่มีเวลาทำเสร็จจริง'}
        return {'key':key,'status':'baseline_unknown','due_at':None,'last_completed_at':None}
    try:due=timestamp(last)+timedelta(days=days)
    except (OverflowError,ValueError,TypeError):return {'key':key,'status':'unknown','due_at':None,'last_completed_at':last,'reason':'คำนวณวันครบกำหนดไม่ได้ กรุณาตรวจรอบที่ตั้งไว้'}
    return {'key':key,'status':'due' if due<=now else 'scheduled','due_at':due.isoformat(),'last_completed_at':last}

def inspection_anchor(row,now):
    """A server-verified lower bound, never a guessed device timestamp."""
    payload=row['payload']
    if payload.get('time_trusted') is not True or payload.get('time_uncertain') is True:return None
    try:
        anchor=timestamp(payload['measurement_not_before'])
        measured=timestamp(payload['measured_at'])
        actual=timestamp(row['actual_at'])
        if anchor>measured or measured>now or anchor>now or abs((actual-measured).total_seconds())>5:return None
        return anchor
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError):return None

def evidenced_inspection(row,point):
    p=row['payload'];count=p.get('evidence_count',0)
    return p.get('point')==point and p.get('complete') is True and ((type(count) is int and count>0) or bool(p.get('evidence_exception')))

def outlet_baseline(db,rows,now):
    """Only a single shared round with both evidenced points can set the cycle."""
    rounds=db.execute("SELECT id,created_at,required_points FROM flowsync_app.inspection_rounds WHERE point_group='outlets'").fetchall()
    complete=[];uncertain=[]
    has_outlet_result=any(evidenced_inspection(row,point) for row in rows for point in ('kitchen','basin'))
    for round in rounds:
        points=round['required_points']
        if not isinstance(points,list) or len(points)!=2 or any(not isinstance(point,str) for point in points) or set(points)!={'kitchen','basin'}:continue
        current=[row for row in rows if row['payload'].get('round_id')==str(round['id'])]
        by_point={point:[row for row in current if evidenced_inspection(row,point)] for point in ('kitchen','basin')}
        if any(not values for values in by_point.values()):continue
        selected=[];unknown=[]
        for point in ('kitchen','basin'):
            candidates=[];unverified=[]
            for row in by_point[point]:
                anchor=inspection_anchor(row,now)
                if anchor is None or anchor<round['created_at'] or round['created_at']>now:unverified.append(row['created_at'])
                else:candidates.append((anchor,row))
            best=max(candidates,key=lambda value:value[0]) if candidates else None
            if best:selected.append(best)
            if unverified and (best is None or max(unverified)>=best[0]):unknown.extend(unverified)
        if len(selected)==2 and not unknown:
            complete.append((min(selected,key=lambda value:(value[0],str(value[1]['id']))),str(round['id']),round['created_at']))
        elif unknown:uncertain.extend(unknown)
    baseline=max(complete,key=lambda value:(value[0][0],value[2],value[1])) if complete else None
    ambiguous=bool(uncertain and (baseline is None or max(uncertain)>=baseline[0][0]))
    return baseline,ambiguous,has_outlet_result

def due_work(db,settings,filters):
    policy=settings.get('schedules',{});now=datetime.now(timezone.utc);result=[]
    for asset in ('anthracite_manganese','carbon','resin'):
        item=next((f for f in filters if f['id']==asset),{})
        result.append(due_item('manual_wash:'+asset,policy.get('manual_wash',{}).get('days'),item.get('last_washed_at'),now))
    coarse=next((f for f in filters if f['id']=='coarse'),{})
    result.append(due_item('coarse_wash:coarse',policy.get('coarse_wash',{}).get('days'),coarse.get('last_washed_at'),now))
    rows=db.execute("SELECT id,user_id,payload,actual_at,created_at FROM flowsync_app.records WHERE kind='inspection' AND NOT cancelled AND payload->>'complete'='true' ORDER BY created_at DESC,id").fetchall()
    for group,points in {'raw':['raw'],'tank2000':['tank2000'],'outlets':['kitchen','basin']}.items():
        if group=='outlets':
            baseline,unverified,has_results=outlet_baseline(db,rows,now)
            completed=baseline[0][0].isoformat() if baseline else None
            item=due_item('inspection:outlets',policy.get(group,{}).get('days'),completed,now)
            if baseline:item.update(source_record_id=str(baseline[0][1]['id']),source_round_id=baseline[1])
            if unverified and item['status'] not in ('unconfigured','unknown'):
                item.update(status='unknown',due_at=None,reason_code='inspection_time_unverified',reason='มีผลครบสองจุดในรอบเดียวกันแต่เวลาไม่ยืนยันหรือก่อนเริ่มรอบ จึงสรุปรอบถัดไปไม่ได้ กรุณาตรวจผลและวัดใหม่เมื่อยืนยันเวลาได้')
            elif baseline is None and has_results and item['status']=='baseline_unknown':
                item.update(status='unknown',reason_code='inspection_round_incomplete',reason='ยังไม่มีหลักฐานครบทั้งสองจุดในรอบปลายทางเดียวกัน กรุณาตรวจงานที่ค้าง')
            result.append(item)
            continue
        last=[];unverified=False
        for point in points:
            candidates=[];unknown=[]
            for row in rows:
                if not evidenced_inspection(row,point):continue
                anchor=inspection_anchor(row,now)
                if anchor is None:unknown.append(row['created_at'])
                else:candidates.append((anchor,row))
            selected=max(candidates,key=lambda value:value[0]) if candidates else None
            if selected:last.append(selected)
            if unknown and (selected is None or max(unknown)>=selected[0]):unverified=True
        baseline=min(last,key=lambda value:value[0]) if len(last)==len(points) else None
        completed=baseline[0].isoformat() if baseline else None
        item=due_item('inspection:'+group,policy.get(group,{}).get('days'),completed,now)
        if baseline:item['source_record_id']=str(baseline[1]['id'])
        if unverified and item['status'] not in ('unconfigured','unknown'):
            item.update(status='unknown',due_at=None,reason_code='inspection_time_unverified',reason='มีผลตรวจครบพร้อมหลักฐานแต่เวลาไม่ยืนยัน จึงสรุปรอบถัดไปไม่ได้ กรุณาตรวจผลและวัดใหม่เมื่อยืนยันเวลาได้')
        result.append(item)
    return result

def routine_still_due(db,payload):
    key=payload.get('routine_key')
    if not key:return True
    if key.startswith('stock_low:'):
        from stock_notice import still_due
        return still_due(db,payload)
    if key.startswith('calibration_missing:'):
        from calibrations import rate_status
        chemical=key.split(':',1)[1]
        rate=rate_status(db).get(chemical)
        if chemical not in ('alum','chlorine') or not rate or rate['status']!='unknown' or rate['record_id'] is not None:return False
        return db.execute("SELECT 1 FROM flowsync_app.records WHERE id::text=%s AND kind='incident' AND payload->>'type'='calibration_missing' AND payload->>'chemical'=%s AND payload->>'status'='open' AND NOT cancelled",(payload.get('anchor_id'),chemical)).fetchone() is not None
    if key.startswith('calibration_expired:'):
        from calibrations import rate_status
        chemical=key.split(':',1)[1]
        rate=rate_status(db).get(chemical)
        return bool(rate and rate['status']=='expired' and rate['record_id']==payload.get('record_id') and rate['valid_until'].isoformat()==payload.get('valid_until'))
    from filter_rules import registry
    settings={r['key']:r['value'] for r in db.execute('SELECT key,value FROM flowsync_app.settings').fetchall()}
    filters=registry(db)
    if key.startswith('filter_due:'):
        from filter_due import still_due
        return still_due(db,payload,filters)
    def matches(item):
        if item['key']!=key or item['status']!='due' or item['last_completed_at']!=payload.get('last_completed_at'):return False
        if not key.startswith('inspection:'):return True
        links=payload.get('links')
        source=payload.get('source_record_id') or (links[0] if isinstance(links,list) and len(links)==1 else None)
        return bool(source and item.get('source_record_id')==source and (not payload.get('source_round_id') or item.get('source_round_id')==payload['source_round_id']))
    return any(matches(item) for item in due_work(db,settings,filters))

def generate_due_tasks():
    from accounts import database
    from filter_rules import registry
    from inspections import ensure_round,POINT_GROUPS
    from psycopg.types.json import Jsonb
    from uuid import uuid4,uuid5,NAMESPACE_URL
    with database() as db:
        db.execute('SELECT pg_advisory_xact_lock(60415003)')
        # In-app reminders must not depend on Push credentials or OS permission.
        db.execute('SELECT pg_advisory_xact_lock(60415002)')
        from notifications import enqueue_reminders,digest_due_routines
        enqueue_reminders(db,datetime.now(timezone.utc))
        digest_due_routines(db,datetime.now(timezone.utc))
        settings={r['key']:r['value'] for r in db.execute('SELECT key,value FROM flowsync_app.settings').fetchall()}
        filters=registry(db)
        due=due_work(db,settings,filters)
        users=db.execute('SELECT id,role FROM flowsync_app.users WHERE active').fetchall()
        if not users:return
        from stock_notice import enqueue as enqueue_stock_notices
        enqueue_stock_notices(db,users)
        from filter_due import enqueue_due
        enqueue_due(db,filters,users)
        from calibrations import rate_status,enqueue_missing_rate_notices
        rates=rate_status(db)
        enqueue_missing_rate_notices(db,rates,users)
        for chemical,rate in rates.items():
            if rate['status']!='expired':continue
            for user in users:
                if user['role']!='admin':continue
                prior=db.execute("SELECT 1 FROM flowsync_app.notification_outbox WHERE recipient_id=%s AND kind='routine' AND payload->>'routine_key'=%s AND payload->>'record_id'=%s AND payload->>'valid_until'=%s AND status<>'superseded' LIMIT 1",(user['id'],'calibration_expired:'+chemical,rate['record_id'],rate['valid_until'].isoformat())).fetchone()
                if prior:continue
                payload={'routine_key':'calibration_expired:'+chemical,'category':'chemicals','chemical':chemical,'record_id':rate['record_id'],'valid_until':rate['valid_until'].isoformat(),'links':[rate['record_id']]}
                db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'routine',%s)",(uuid4(),user['id'],rate['record_id'],Jsonb(payload)))
        for item in due:
            if item['status']!='due':continue
            key=item['key'];category='water' if key.startswith('inspection:') else 'filters'
            if category=='water':
                group=key.split(':')[1]
                source=db.execute("SELECT id,user_id FROM flowsync_app.records WHERE id::text=%s AND kind='inspection' AND NOT cancelled AND payload->>'point'=ANY(%s)",(item.get('source_record_id'),POINT_GROUPS[group])).fetchone()
                if not source:continue
                ensure_round(db,{'id':source['user_id']},group,trigger='due:'+key+':'+item['last_completed_at'],reason='ถึงรอบตรวจตามกำหนด')
            else:
                asset=key.split(':')[1]
                if key.startswith('coarse_wash:'):source=db.execute("SELECT id,user_id FROM flowsync_app.records WHERE kind='work' AND NOT cancelled AND payload->>'workflow'='coarse_wash' AND payload->>'status'='completed' AND actual_at=%s LIMIT 1",(timestamp(item['last_completed_at']),)).fetchone()
                else:source=db.execute("SELECT id,user_id FROM flowsync_app.records WHERE kind='work' AND NOT cancelled AND (payload->'vessel_completed_at'->>%s)::timestamptz=%s LIMIT 1",(asset,timestamp(item['last_completed_at']))).fetchone()
                if not source:continue
            for user in users:
                if category=='water':
                    prior=db.execute("SELECT 1 FROM flowsync_app.notification_outbox WHERE recipient_id=%s AND incident_id=%s AND kind='routine' AND payload->>'routine_key'=%s AND payload->>'last_completed_at'=%s AND status<>'superseded' LIMIT 1",(user['id'],source['id'],key,item['last_completed_at'])).fetchone()
                    if prior:continue
                event_id=uuid4() if category=='water' else uuid5(NAMESPACE_URL,'flowsync:due:'+key+':'+item['last_completed_at']+':'+str(user['id']))
                payload={**item,'routine_key':key,'category':category,'links':[str(source['id'])]}
                db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'routine',%s) ON CONFLICT(id) DO NOTHING",(event_id,user['id'],source['id'],Jsonb(payload)))

async def business_task_loop():
    import asyncio,logging
    while True:
        try:
            from filter_meter import refresh_household_meter
            await asyncio.to_thread(refresh_household_meter)
        except Exception as error:logging.getLogger('uvicorn.error').warning('Meter observation unavailable (%s)',type(error).__name__)
        try:
            await asyncio.to_thread(generate_due_tasks)
            from backups import file_backup_status
            from backup_health import report_health
            status=await asyncio.to_thread(file_backup_status)
            if status.get('configured') and status['status']!='backup_written':await asyncio.to_thread(report_health,status['status'])
        except Exception as error:logging.getLogger('uvicorn.error').warning('Due task evaluation unavailable (%s)',type(error).__name__)
        try:
            from tank_monitor import observe_chemical_sensors, observe_tank500
            await asyncio.to_thread(observe_chemical_sensors)
            await asyncio.to_thread(observe_tank500)
        except Exception as error:logging.getLogger('uvicorn.error').warning('Tank signal monitoring unavailable (%s)',type(error).__name__)
        await asyncio.sleep(30)
