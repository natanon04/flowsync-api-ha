from datetime import date,datetime,timedelta,timezone
THAI=timezone(timedelta(hours=7))
ASSETS={'glass':'สารกรองแก้ว 12×52','coarse':'กรองหยาบ','anthracite_manganese':'แอนทราไซต์ + แมงกานิส','carbon':'คาร์บอน','resin':'เรซิ่น','pp':'PP 20 นิ้ว 5 ไมครอน','uf':'UF'}

def lifetime(policy,*,now,confirmed_liters=None,volume_history_complete=None,volume_uncertain=False):
    confidence=policy.get('date_confidence','unknown')
    installed=policy.get('installed_at')
    age=None;due_at=None;time_status='unknown';time_reason=None
    if policy.get('interval_days') and (not installed or confidence=='unknown'):
        try:now.date()+timedelta(days=policy['interval_days'])
        except (OverflowError,ValueError,TypeError):time_reason='interval_out_of_range'
    try:
        if installed and confidence!='unknown':
            started=date.fromisoformat(installed[:10]);age=(now.astimezone(THAI).date()-started).days
            if age<0:age=None
            if policy.get('interval_days') and age is not None:
                try:
                    due_at=(started+timedelta(days=policy['interval_days'])).isoformat()
                    time_status='due' if age>=policy['interval_days'] else 'tracking'
                except (OverflowError,ValueError,TypeError):time_reason='interval_out_of_range'
    except (ValueError,TypeError):age=None
    time_due=time_status=='due'
    liters_due=confirmed_liters is not None and policy.get('max_liters') is not None and confirmed_liters>=policy['max_liters']
    volume_status='unconfigured' if policy.get('max_liters') is None else 'due' if liters_due else 'unknown' if confirmed_liters is None or volume_history_complete is False or volume_uncertain else 'tracking'
    configured=time_status!='unknown' or (confirmed_liters is not None and policy.get('max_liters') is not None)
    time_unknown=bool(policy.get('interval_days')) and time_status=='unknown'
    # With no meter, the agreed fallback is time-only. Once a meter is active,
    # an incomplete lower bound cannot prove that the volume threshold is safe.
    volume_unknown=volume_history_complete is not None and volume_status=='unknown' and policy.get('max_liters') is not None
    status='due' if time_due or liters_due else 'unknown' if time_unknown or volume_unknown or not configured else 'tracking'
    return {'age_days':age,'date_confidence':confidence,'due_at':due_at,'time_status':time_status,'time_reason':time_reason,'volume_status':volume_status,'confirmed_liters':confirmed_liters,'status':status,'basis':'time_only' if confirmed_liters is None else 'time_and_measured_usage','water_scope':'Only measured household usage after PP/UF; unmetered wash water excluded.'}

def counter_update(previous,new_reading,calibration):
    import math
    state=dict(previous)
    if previous.get('uncertain') or previous.get('last_counter') is None or new_reading<previous['last_counter'] or calibration!=previous.get('calibration'):
        state['uncertain']=True;state['observed_counter']=new_reading;return state
    total=previous.get('confirmed_liters',0)+(new_reading-previous['last_counter'])
    if not math.isfinite(total):
        state['uncertain']=True;state['observed_counter']=new_reading;return state
    state['confirmed_liters']=total
    state['last_counter']=new_reading;return state

def registry(db):
    setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='filters'").fetchone()
    policies=setting['value'] if setting else {}
    changes=db.execute("SELECT id,payload,actual_at FROM flowsync_app.records WHERE kind='filter_change' AND NOT cancelled ORDER BY actual_at DESC").fetchall()
    washes=db.execute("SELECT id,payload,actual_at FROM flowsync_app.records WHERE kind='work' AND NOT cancelled ORDER BY actual_at DESC").fetchall()
    result=[]
    for asset,name in ASSETS.items():
        policy=dict(policies.get(asset,{}) or {})
        last=next((r for r in changes if r['payload'].get('asset')==asset and r['payload'].get('full_vessel') is True and (r['payload'].get('evidence_count',0)>0 or r['payload'].get('evidence_exception'))),None)
        pp=next((r for r in washes if asset=='pp' and r['payload'].get('workflow')=='pp_replace' and r['payload'].get('status')=='completed' and (r['payload'].get('evidence_count',0)>0 or r['payload'].get('evidence_exception'))),None)
        if pp and (not last or pp['actual_at']>last['actual_at']):last=pp
        washed=[]
        for row in washes:
            p=row['payload']
            if not p.get('evidence_count') and not p.get('evidence_exception'):continue
            if p.get('workflow')=='manual_wash' and asset in ('anthracite_manganese','carbon','resin') and p.get('vessels',[False]*3)[('anthracite_manganese','carbon','resin').index(asset)] is True:
                stamp=p.get('vessel_completed_at',{}).get(asset)
                if stamp:washed.append(datetime.fromisoformat(stamp.replace('Z','+00:00')))
            if asset=='coarse' and p.get('workflow')=='coarse_wash' and p.get('status')=='completed':washed.append(row['actual_at'])
        last_washed=max(washed).isoformat() if washed else None
        if last:policy.update(installed_at=last['actual_at'].astimezone(THAI).date().isoformat(),date_confidence='exact')
        from filter_meter import asset_volume
        volume=asset_volume(db,asset,str(last['id']) if last else None)
        liters=volume.get('confirmed_liters') if volume else None
        result.append({'id':asset,'name':name,'policy':policy,'last_washed_at':last_washed,'last_full_change_id':str(last['id']) if last else None,**lifetime(policy,now=datetime.now(timezone.utc),confirmed_liters=liters,volume_history_complete=volume.get('volume_history_complete') if volume else None,volume_uncertain=volume.get('volume_uncertain',False) if volume else False),**(volume or {})})
    return result

def stock_alerts(stock,policy):
    from decimal import Decimal,InvalidOperation
    alerts=[]
    if not isinstance(policy,dict):return alerts
    for chemical,rule in policy.items():
        if not isinstance(chemical,str) or chemical.startswith('_') or not isinstance(rule,dict):continue
        value=rule.get('minimum_amount')
        if type(value) not in (int,float,Decimal):continue
        try:
            amount=Decimal(str(value));unit=rule.get('unit')
            if not amount.is_finite() or amount<0 or unit not in ('g','kg','mL','L'):continue
        except (InvalidOperation,ValueError,TypeError):continue
        if unit=='g':amount/=1000;unit='kg'
        elif unit=='mL':amount/=1000;unit='L'
        matching=next((row for row in stock if row['chemical']==chemical and row['unit']==unit),None)
        try:
            if matching is not None and Decimal(str(matching['balance'])).is_finite() and (matching['balance']<=amount or matching.get('uncertain') is True):alerts.append({'chemical':chemical,'balance':matching['balance'],'unit':unit,'minimum':amount,'uncertain':matching.get('uncertain',False)})
        except (InvalidOperation,ValueError,TypeError):continue
    return alerts
