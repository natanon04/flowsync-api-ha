"""Read-only 500 L level-signal monitoring; never controls the pump."""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictBool
from psycopg.types.json import Jsonb

from accounts import SignedIn, database
from readings import read_bindings, tank500

router = APIRouter(prefix='/api/v1', tags=['Tank signal monitoring'])
ROLES = ('tank500_upper', 'tank500_lower')
CHEMICAL_ROLES = ('alum_empty', 'chlorine_empty', 'soda_empty')


def binding_snapshot(db):
    row = db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
    bindings = row['value'] if row and isinstance(row['value'], dict) else {}
    return {role: bindings.get(role, {}) for role in ROLES}


def sample(bindings):
    readings = read_bindings(bindings, ROLES)
    level = tank500(*(readings[role].get('wet') for role in ROLES))
    return readings, level


def observe_tank500():
    # No configured sources means setup has not yet been attempted; do not
    # manufacture a fault for an uninstalled integration.
    with database() as db:
        db.execute('SELECT pg_advisory_xact_lock(60415005)')
        bindings = binding_snapshot(db)
        existing = db.execute("SELECT id,user_id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='tank500_signal' AND payload->>'status'='open' FOR UPDATE").fetchone()
        if not existing and not any(isinstance(v, dict) and v.get('entity_id') for v in bindings.values()):
            return
        readings, level = sample(bindings)
        if binding_snapshot(db) != bindings:
            return  # An older observation cannot describe the new binding.
        admins = db.execute("SELECT id FROM flowsync_app.users WHERE active AND role='admin' ORDER BY id").fetchall()
        if not admins and not existing:
            return
        now = datetime.now(timezone.utc)
        bad = level['quality'] != 'fresh'
        if not existing and not bad:
            return
        evidence = {'upper': readings[ROLES[0]], 'lower': readings[ROLES[1]], 'level': level}
        if existing:
            before = existing['payload']
            previous = before.get('last_signal_state')
            state = 'unknown' if bad else 'available'
            old_evidence = before.get('last_signal') or {}
            def signature(data):
                return tuple((data.get(role) or {}).get(key) for role in ('upper', 'lower') for key in ('entity_id', 'quality', 'wet', 'reason'))
            previous_bindings = before.get('signal_bindings')
            if previous == state and signature(old_evidence) == signature(evidence) and previous_bindings == bindings:
                return
            incident = {**before, 'last_signal_state': state, 'last_observed_at': now.isoformat(), 'last_signal': evidence, 'signal_bindings': bindings}
            if bad and previous == 'available' and previous_bindings == bindings:
                incident.update(recurrence_count=incident.get('recurrence_count', 1)+1, last_recurred_at=now.isoformat())
            db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(incident), existing['id']))
            from business import audit
            audit(db, admins[0] if admins else {'id': existing['user_id']}, existing['id'], 'tank500_signal_changed', before, incident, 'Read-only observation; incident remains open')
            return
        iid = uuid4()
        recipients = [admin['id'] for admin in admins]
        incident = {'type': 'tank500_signal', 'asset': 'tank500', 'status': 'open', 'opened_at': now.isoformat(), 'last_observed_at': now.isoformat(), 'last_signal_state': 'unknown', 'last_signal': evidence, 'signal_bindings': bindings, 'recurrence_count': 1, 'recipients': recipients, 'actor_source': 'read_only_monitor'}
        db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)", (iid, admins[0]['id'], Jsonb(incident), now, 'system:'+str(iid)))
        from business import audit
        audit(db, admins[0], iid, 'tank500_signal_opened', None, incident, 'Read-only signal observation; pump state not inferred')
        for recipient in recipients:
            db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'opened',%s)", (uuid4(), recipient, iid, Jsonb({'incident_type': 'tank500_signal', 'incident_status': 'open'})))


class TankCheck(BaseModel):
    on_site_checked: StrictBool


class SensorHealthCheck(BaseModel):
    on_site_checked: StrictBool
    sensor_confirmed_normal: StrictBool
    no_refill_performed: StrictBool


@router.post('/incidents/{incident_id}/sensor-check')
def close_sensor_incident_after_check(incident_id: UUID, body: SensorHealthCheck, user: SignedIn):
    """Record human sensor review; recovery remains pending without controller proof."""
    if body.on_site_checked is not True or body.sensor_confirmed_normal is not True or body.no_refill_performed is not True:
        raise HTTPException(422, 'Confirm the on-site sensor check, normal sensor, and no refill')
    from business import audit
    with database() as db:
        row = db.execute("SELECT payload FROM flowsync_app.records WHERE id=%s AND kind='incident' AND payload->>'type'='sensor_unknown' FOR UPDATE", (incident_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Sensor incident not found')
        before = row['payload']
        chemical = before.get('chemical')
        if chemical not in ('alum', 'chlorine', 'soda'):
            raise HTTPException(409, {'code': 'sensor_source_unavailable'})
        configured = db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
        bindings = configured['value'] if configured and isinstance(configured['value'], dict) else {}
        role = f'{chemical}_empty'
        binding = bindings.get(role)
        if not isinstance(binding, dict) or not binding.get('entity_id'):
            raise HTTPException(409, {'code': 'sensor_source_unavailable'})
        reading = read_bindings(bindings, (role,))[role]
        if reading.get('quality') != 'fresh' or reading.get('empty') is not False:
            raise HTTPException(409, {'code': 'sensor_signal_not_ready', 'quality': reading.get('quality'), 'empty': reading.get('empty')})
        latest = db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
        current_bindings = latest['value'] if latest and isinstance(latest['value'], dict) else {}
        if current_bindings != bindings:
            raise HTTPException(409, {'code': 'sensor_source_changed'})
        if before.get('status') != 'open':
            raise HTTPException(409, 'Sensor incident is not open')
        now = datetime.now(timezone.utc).isoformat()
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', ('pump-recovery:' + chemical,))
        recovery = db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='pump_recovery' AND payload->>'chemical'=%s AND payload->>'status'='open' AND NOT cancelled ORDER BY created_at LIMIT 1 FOR UPDATE", (chemical,)).fetchone()
        recovery_id = recovery['id'] if recovery else uuid4()
        recipients = list(dict.fromkeys((recovery['payload'].get('recipients', []) if recovery else []) + before.get('recipients', [])))
        if recovery:
            recovery_payload = {**recovery['payload'], 'links': list(dict.fromkeys(recovery['payload'].get('links', []) + [str(incident_id)])), 'sensor_incident_ids': list(dict.fromkeys(recovery['payload'].get('sensor_incident_ids', []) + [str(incident_id)])), 'recipients': recipients}
            db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(recovery_payload), recovery_id))
        else:
            recovery_payload = {'type':'pump_recovery','status':'open','chemical':chemical,'opened_at':now,'pump_readiness':'unknown','pump_protection':'unconfirmed','controller_attestation_received':False,'sensor_incident_ids':[str(incident_id)],'links':[str(incident_id)],'recipients':recipients}
            db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)", (recovery_id,user['id'],Jsonb(recovery_payload),now,'system:'+str(recovery_id)))
            audit(db,user,recovery_id,'pump_recovery_opened',None,recovery_payload,'Sensor incident checked on site; controller attestation still required')
        after = {
            **before,
            'status': 'closed',
            'closed_at': now,
            'closed_by': user['id'],
            'on_site_sensor_check': {
                'checked': True,
                'sensor_confirmed_normal': True,
                'no_refill_performed': True,
                'inspector_id': user['id'],
                'checked_at': now,
                'source': reading,
            },
            'pump_recovery_id': str(recovery_id),
            'pump_readiness': 'unknown',
            'pump_protection': 'unconfirmed',
        }
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(after), incident_id))
        audit(db, user, incident_id, 'sensor_unknown_checked', before, after, 'On-site sensor review; controller recovery remains unconfirmed')
        for recipient in before.get('recipients', []):
            db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'checked_pending_recovery',%s)", (uuid4(), recipient, incident_id, Jsonb({'incident_type': 'sensor_unknown', 'incident_status': 'closed', 'pump_recovery_status': 'unknown', 'inspector_id': user['id']})))
    return {'incident_status': 'closed', 'pump_recovery_id': str(recovery_id), 'pump_readiness': 'unknown', 'pump_protection': 'unconfirmed', 'controller_attestation_received': False, 'device_command_sent': False}


def observe_chemical_sensors():
    """Open read-only uncertainty incidents for configured stale/unavailable sources."""
    with database() as db:
        db.execute('SELECT pg_advisory_xact_lock(60415006)')
        configured = db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
        bindings = configured['value'] if configured and isinstance(configured['value'], dict) else {}
        roles = tuple(role for role in CHEMICAL_ROLES if isinstance(bindings.get(role), dict) and bindings[role].get('entity_id'))
        if not roles:
            return
        readings = read_bindings(bindings, roles)
        latest = db.execute("SELECT value FROM flowsync_app.settings WHERE key='bindings'").fetchone()
        current_bindings = latest['value'] if latest and isinstance(latest['value'], dict) else {}
        if current_bindings != bindings:
            return
        admins = db.execute("SELECT id FROM flowsync_app.users WHERE active AND role='admin' ORDER BY id").fetchall()
        now = datetime.now(timezone.utc)
        from business import audit
        for role in roles:
            chemical = role.removesuffix('_empty')
            reading = readings[role]
            bad = reading.get('quality') != 'fresh'
            existing = db.execute("SELECT id,user_id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='sensor_unknown' AND payload->>'chemical'=%s AND payload->>'status'='open' AND NOT cancelled ORDER BY created_at LIMIT 1 FOR UPDATE", (chemical,)).fetchone()
            if not existing and (not bad or not admins):
                continue
            state = 'unknown' if bad else 'available'
            if existing:
                before = existing['payload']
                old = before.get('last_signal') or {}
                signature = lambda item: (item.get('quality'), item.get('value'), item.get('empty'), item.get('entity_id'), item.get('reason'))
                if before.get('last_signal_state') == state and signature(old) == signature(reading):
                    continue
                after = {**before, 'last_signal_state':state, 'last_signal':reading, 'last_observed_at':now.isoformat()}
                if bad and before.get('last_signal_state') == 'available':
                    after.update(recurrence_count=before.get('recurrence_count', 1)+1, last_recurred_at=now.isoformat())
                db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(after), existing['id']))
                audit(db, admins[0] if admins else {'id':existing['user_id']}, existing['id'], 'chemical_sensor_signal_changed', before, after, 'Read-only observation; controller protection is not verified')
                continue
            recipients = [admin['id'] for admin in admins]
            iid = uuid4()
            recovery = db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='pump_recovery' AND payload->>'chemical'=%s AND payload->>'status'='open' AND NOT cancelled ORDER BY created_at LIMIT 1 FOR UPDATE", (chemical,)).fetchone()
            links = []
            recovery_id = None
            if recovery:
                recovery_id = str(recovery['id'])
                recovery_payload = {**recovery['payload'], 'links':list(dict.fromkeys(recovery['payload'].get('links', [])+[str(iid)])), 'sensor_incident_ids':list(dict.fromkeys(recovery['payload'].get('sensor_incident_ids', [])+[str(iid)])), 'recipients':list(dict.fromkeys(recovery['payload'].get('recipients', [])+recipients))}
                db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(recovery_payload), recovery['id']))
                links.append(recovery_id)
            incident = {'type':'sensor_unknown','asset':chemical,'chemical':chemical,'status':'open','opened_at':now.isoformat(),'last_observed_at':now.isoformat(),'last_signal_state':'unknown','last_signal':reading,'recurrence_count':1,'recipients':recipients,'actor_source':'read_only_monitor','pump_protection':'unconfirmed','controller_attestation_received':False,'links':links,**({'pump_recovery_id':recovery_id} if recovery_id else {})}
            db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)", (iid, admins[0]['id'], Jsonb(incident), now, 'system:'+str(iid)))
            audit(db, admins[0], iid, 'chemical_sensor_signal_unknown', None, incident, 'Read-only observation; controller protection is not verified')
            for recipient in recipients:
                db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'opened',%s)", (uuid4(), recipient, iid, Jsonb({'incident_type':'sensor_unknown','chemical':chemical,'incident_status':'open','pump_protection':'unconfirmed'})))


@router.post('/incidents/{incident_id}/tank500-check')
def close_after_check(incident_id: UUID, body: TankCheck, user: SignedIn):
    if body.on_site_checked is not True:
        raise HTTPException(422, 'On-site check must be confirmed')
    with database() as db:
        db.execute('SELECT pg_advisory_xact_lock(60415005)')
        bindings = binding_snapshot(db)
        readings, level = sample(bindings)
        if level['quality'] != 'fresh':
            raise HTTPException(409, {'code': 'tank500_signal_not_ready'})
        if binding_snapshot(db) != bindings:
            raise HTTPException(409, {'code': 'tank500_signal_not_ready'})
        row = db.execute("SELECT payload FROM flowsync_app.records WHERE id=%s AND kind='incident' AND payload->>'type'='tank500_signal' FOR UPDATE", (incident_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Tank signal incident not found')
        before = row['payload']
        if before.get('status') != 'open':
            raise HTTPException(409, 'Incident already closed')
        now = datetime.now(timezone.utc).isoformat()
        after = {**before, 'status': 'closed', 'closed_at': now, 'closed_by': user['id'], 'on_site_checked': True, 'last_signal_state': 'available', 'last_observed_at': now, 'last_signal': {'upper': readings[ROLES[0]], 'lower': readings[ROLES[1]], 'level': level}, 'signal_bindings': bindings}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(after), incident_id))
        from business import audit
        audit(db, user, incident_id, 'tank500_signal_checked', before, after, 'On-site check; no pump or automation command')
        for recipient in after.get('recipients', []):
            db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'checked',%s)", (uuid4(), recipient, incident_id, Jsonb({'incident_type': 'tank500_signal', 'incident_status': 'closed', 'inspector_id': user['id']})))
    return {'incident_status': 'closed', 'pump_state_verified': False, 'device_command_sent': False}
