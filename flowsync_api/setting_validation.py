"""Validate configuration shape before it can affect runtime evidence rules."""
import math
import re
from datetime import date,datetime,timedelta

def validate_setting(key,value):
    def obj(v):
        if not isinstance(v,dict):raise ValueError('Configuration group must be an object')
        return v
    def number(v,*,integer=False,zero=False,signed=False):
        if v is None:return
        if type(v) not in (int,float) or not math.isfinite(v) or (not signed and (v<0 if zero else v<=0)) or (integer and int(v)!=v):raise ValueError('Invalid numeric configuration')
    def interval(v):
        number(v,integer=True)
        if v is not None:
            try:date.today()+timedelta(days=v)
            except (OverflowError,ValueError,TypeError):raise ValueError('Day interval exceeds supported date range') from None
    def text(v):
        if v is not None and (not isinstance(v,str) or len(v)>500):raise ValueError('Invalid configuration text')
    def choice(v,allowed):
        if v is not None and v not in allowed:raise ValueError('Unsupported configuration option')
    def day(v):
        if v is not None:
            text(v);date.fromisoformat(v)
    for name,v in value.items():
        if name=='_version':continue
        if key=='instrument':
            if name=='units':
                for unit in obj(v).values():text(unit)
            elif name=='valid_until' and v:
                t=datetime.fromisoformat(v.replace('Z','+00:00'))
                if t.tzinfo is None:raise ValueError('Instrument expiry requires timezone')
            elif name=='status':choice(v,{'unknown','ready','expired'})
            else:text(v)
        elif key=='thresholds':
            if name not in {'raw','tank2000','kitchen','basin'}:raise ValueError('Unknown inspection point')
            for metric,bounds in obj(v).items():
                if metric=='_changed_at':continue
                if metric=='max_age_seconds':number(bounds);continue
                if metric not in {'EC','TDS','pH','SALT','TEMP'}:raise ValueError('Unknown metric')
                bounds=obj(bounds)
                for bound in bounds.values():number(bound,signed=True)
                if bounds.get('min') is not None and bounds.get('max') is not None and bounds['min']>bounds['max']:raise ValueError('Minimum exceeds maximum')
        elif key in {'filters','recipes','calibration','bindings','stock_policy'}:
            if key=='bindings':
                sensor_roles={'tank2000','household_usage','controller_status'}
                binary_roles={'tank500_upper','tank500_lower','alum_empty','chlorine_empty','soda_empty','sensor_fault_lockout','alum_pump_running','chlorine_pump_running','soda_pump_running'}
                entity=obj(v).get('entity_id')
                if entity and ((name in sensor_roles and not entity.startswith('sensor.')) or (name in binary_roles and not entity.startswith('binary_sensor.'))):
                    raise ValueError('Entity domain does not match binding role')
            for field,item in obj(v).items():
                if key=='filters' and field=='installed_at':day(item)
                elif field=='date_confidence':choice(item,{'unknown','approximate','exact'})
                elif field in {'ingredient_unit','unit'}:choice(item,{'kg','g','L','mL'})
                elif field in {'wet_state','empty_state'}:choice(item,{'on','off'})
                elif field=='entity_id':
                    text(item)
                    if item and not re.fullmatch(r'[a-z_]+\.[a-zA-Z0-9_]+',item):raise ValueError('Invalid Entity ID')
                elif field=='interval_days':interval(item)
                else:number(item,integer=field=='min_samples',zero=field in {'max_variance_pct','minimum_amount'})
        elif key=='schedules':
            if name=='offline_time_max_age_seconds':number(v)
            else:
                for days in obj(v).values():interval(days)
        elif key=='retention' and name=='type_groups':
            for group in obj(v).values():choice(group,{'important','general'})
        elif key in {'retention','session_policy'}:number(v,integer=key=='retention')
        elif key=='notifications':
            for minutes in obj(v).values():number(minutes)
        elif key=='backup':
            # Backup secrets and storage paths belong to environment configuration.
            number(v)
