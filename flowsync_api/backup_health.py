"""Persist backup health on the primary DB, independent of a full/offline backup target.
No destination paths, encryption keys or exception messages enter health/audit/outbox.
"""
import logging
from datetime import datetime,timezone
from uuid import uuid4
from psycopg.types.json import Jsonb
from accounts import database


def report_health(state,*,attempt=False,retention_cleanup=None):
    if state not in {'failed','stale','unknown','backup_written','retention_warning'}:return
    try:
        with database() as db:
            db.execute('SELECT pg_advisory_xact_lock(60415004)')
            admins=db.execute("SELECT id FROM flowsync_app.users WHERE active AND role='admin' ORDER BY id").fetchall()
            if not admins:return
            actor=admins[0]['id'];now=datetime.now(timezone.utc).isoformat()
            prior=db.execute("SELECT value FROM flowsync_app.settings WHERE key='_backup_health'").fetchone()
            health=dict(prior['value']) if prior else {}
            if not attempt and health.get('last_attempt_status')=='failed':state='failed'
            health.update(health_status=state,observed_at=now)
            if retention_cleanup is not None:health['retention_cleanup']=retention_cleanup
            if attempt:health.update(last_attempt_at=now,last_attempt_status='failed' if state=='failed' else 'written')
            db.execute("INSERT INTO flowsync_app.settings(key,value,updated_by) VALUES('_backup_health',%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_by=excluded.updated_by,updated_at=now()",(Jsonb(health),actor))
            existing=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='backup_health' AND payload->>'status'='open' FOR UPDATE").fetchone()
            if state=='backup_written':
                if not existing:return
                iid=existing['id'];p={**existing['payload'],'status':'closed','closed_at':now,'backup_file_verified':True,'restore_verified':False}
                db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(p),iid))
                recipients=p['recipients'];kind='backup_recovered'
            elif existing:
                p={**existing['payload'],'backup_status':state,'last_observed_at':now}
                db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(p),existing['id']))
                return
            else:
                iid=uuid4();recipients=[r['id'] for r in admins];kind='backup_warning'
                p={'type':'backup_health','asset':'backend_backup','status':'open','backup_status':state,'opened_at':now,'recipients':recipients,'recurrence_count':1,'restore_verified':False,'actor_source':'backend_scheduler'}
                db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)",(iid,actor,Jsonb(p),now,'system:'+str(iid)))
            db.execute('INSERT INTO flowsync_app.audit(actor_id,record_id,action,after_value,reason) VALUES(%s,%s,%s,%s,%s)',(actor,iid,kind,Jsonb(p),'Automated backup health observation; no device command or restore certification'))
            for recipient in recipients:
                db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,iid,kind,Jsonb({'backup_status':state,'restore_verified':False})))
    except Exception as error:
        logging.getLogger('uvicorn.error').warning('Backup health persistence unavailable (%s)',type(error).__name__)
