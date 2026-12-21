"""Pure business rules. None of these functions contacts a controller."""
from datetime import datetime, timezone

METRICS = {'EC', 'TDS', 'pH', 'SALT', 'TEMP'}

def timestamp(value):
    if isinstance(value, datetime): return value
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None: raise ValueError('Timezone required')
    return dt

def inspection_eligible(sample, *, incident_opened, system_changed, max_age_seconds, now):
    if not max_age_seconds or not sample.get('time_trusted') or not sample.get('instrument_ready'): return False
    if set(sample.get('measurements', {})) != METRICS: return False
    if sample.get('conflict') or sample.get('time_uncertain'): return False
    measured = timestamp(sample['measured_at'])
    return measured > incident_opened and measured > system_changed and 0 <= (now-measured).total_seconds() <= max_age_seconds

def command_transition(current, event):
    state = dict(current)
    if event == 'timeout': state.update(status='unknown', paused=True, locked=True)
    elif event == 'accepted': state['status']='accepted'
    elif event == 'output_off': state['status']='output_off_unverified'
    elif event in ('physical_stop','on_site_stop'): state.update(status='completed', locked=False)
    elif event == 'mismatch': state.update(status='mismatch', paused=True, locked=True)
    return state

def validate_work(payload):
    if payload.get('workflow')=='manual_wash':
        vessels=payload.get('vessels',[False,False,False])
        if not isinstance(vessels,list) or len(vessels)!=3 or any(type(v) is not bool for v in vessels):raise ValueError('ต้องมีสถานะถังกรองสามถัง')
        steps=payload.get('vessel_steps',{})
        completed=payload.get('vessel_completed_at',{})
        if not isinstance(steps,dict) or not isinstance(completed,dict):raise ValueError('ข้อมูลขั้นตอนรายถังไม่ถูกต้อง')
        for index,asset in enumerate(('anthracite_manganese','carbon','resin')):
            if vessels[index]:
                if not all(vessels[:index]):raise ValueError('ต้องล้างตามลำดับทีละถัง')
                detail=steps.get(asset,{})
                if not isinstance(detail,dict) or not all(detail.get(k) is True for k in ('backwash','rinse','filter')):raise ValueError('ต้องยืนยันขั้นตอนหน้างานครบรายถัง')
                if detail.get('weak_flow') and detail.get('weak_flow_returned') is not True:raise ValueError('ต้องตรวจทำขั้นตอนไหลเบาและกลับ BACK WASH ให้ครบ')
                try:
                    done=timestamp(completed[asset])
                    if done>datetime.now(timezone.utc):raise ValueError()
                except (KeyError,TypeError,ValueError,AttributeError):raise ValueError('ต้องระบุเวลาทำเสร็จรายถังที่ถูกต้อง') from None
    if payload.get('status') != 'completed': return
    if payload.get('workflow') == 'drain':
        valves = payload.get('valves', [])
        if not valves or not all(v is True for v in valves): raise ValueError('ต้องตรวจปิดวาล์วครบทุกถัง')
        if not payload.get('stopped_confirmed'): raise ValueError('ยังไม่มีหลักฐานยืนยันหยุดผลิต')
    if not payload.get('evidence_count') and not payload.get('evidence_exception'):
        raise ValueError('รอหลักฐานรูปหรือการยกเว้นจากผู้ดูแล')

def retention_due(created, now, *, important, disputed):
    if disputed: return False
    years = 5 if important else 1
    try: anniversary = created.replace(year=created.year+years)
    except ValueError: anniversary = created.replace(year=created.year+years, day=28)
    return now >= anniversary

def recipe_deviation(payload,recipe):
    """Compare only known, dimension-compatible actual full-batch quantities."""
    from decimal import Decimal,InvalidOperation
    if not isinstance(recipe,dict):return None
    units={'g':('mass','0.001'),'kg':('mass','1'),'mL':('volume','0.001'),'L':('volume','1')}
    try:
        actual_unit=units[payload['ingredient_unit']];recipe_unit=units[recipe['ingredient_unit']]
        if actual_unit[0]!=recipe_unit[0]:return None
        a=Decimal(str(payload['ingredient_amount']))*Decimal(actual_unit[1]);b=Decimal(str(recipe['ingredient_amount']))*Decimal(recipe_unit[1])
        actual_liters=Decimal(str(payload['solution_liters']));recipe_liters=Decimal(str(recipe['solution_liters']))
        if not all(v.is_finite() and v>0 for v in (a,b,actual_liters,recipe_liters)):return None
        return a/actual_liters!=b/recipe_liters
    except (KeyError,TypeError,ValueError,InvalidOperation):return None
