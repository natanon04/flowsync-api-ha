"""Routine alerts derived from recorded reserve stock; no inferred inventory."""
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb


def stock_snapshot(db):
    """Read balance, missing consumption and policy from one MVCC snapshot."""
    rows=db.execute("""WITH stock AS (
        SELECT chemical,unit,sum(amount) AS balance FROM flowsync_app.stock_movements GROUP BY chemical,unit
    ), uncertain AS (
        SELECT DISTINCT payload->>'chemical' AS chemical FROM flowsync_app.records
        WHERE kind='batch' AND NOT cancelled AND payload->>'chemical' IN ('alum','chlorine','soda')
        AND ((payload->>'ingredient_amount') IS NULL OR NULLIF(payload->>'ingredient_unit','') IS NULL)
    ) SELECT t.*,p.policy FROM (
        SELECT s.chemical,s.unit,s.balance,u.chemical AS uncertain_chemical
        FROM stock s FULL OUTER JOIN uncertain u ON u.chemical=s.chemical
    ) t RIGHT JOIN (
        SELECT COALESCE((SELECT value FROM flowsync_app.settings WHERE key='stock_policy'),'{}'::jsonb) AS policy
    ) p ON true""").fetchall()
    uncertain=sorted({r['uncertain_chemical'] for r in rows if r['uncertain_chemical'] is not None})
    stock=[{'chemical':r['chemical'],'unit':r['unit'],'balance':r['balance'],
            'shortage':r['balance']<0,'uncertain':r['uncertain_chemical'] is not None}
           for r in rows if r['chemical'] is not None]
    return stock,uncertain,rows[0]['policy'] if rows else {}


def current_alerts(db):
    from filter_rules import stock_alerts
    stock,_,policy=stock_snapshot(db)
    return stock_alerts(stock,policy)


def still_due(db,payload):
    chemical=payload.get('chemical')
    if payload.get('routine_key')!='stock_low:'+str(chemical):return False
    if not any(item['chemical']==chemical for item in current_alerts(db)):return False
    return db.execute("SELECT 1 FROM flowsync_app.records WHERE id::text=%s AND kind='incident' AND payload->>'type'='stock_low' AND payload->>'chemical'=%s AND payload->>'status'='open' AND NOT cancelled",(payload.get('anchor_id'),chemical)).fetchone() is not None


def enqueue(db,users):
    if not users:return
    from business import audit
    now=datetime.now(timezone.utc)
    alerts={item['chemical']:item for item in current_alerts(db)}
    rows=db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='stock_low' AND payload->>'status'='open' AND NOT cancelled FOR UPDATE").fetchall()
    active={}
    for row in rows:
        chemical=row['payload'].get('chemical')
        if chemical in alerts and chemical not in active:
            active[chemical]=row
        else:
            after={**row['payload'],'status':'closed','closed_at':now.isoformat(),'resolution':'condition_changed'}
            db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(after),row['id']))
            audit(db,users[0],row['id'],'stock_low_condition_changed',row['payload'],after,'Recorded stock or policy changed; no physical stock inferred')
    for chemical in alerts:
        if chemical in active:iid=active[chemical]['id']
        else:
            iid=uuid4()
            payload={'type':'stock_low','chemical':chemical,'status':'open','opened_at':now.isoformat(),'actor_source':'due_worker'}
            db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)",(iid,users[0]['id'],Jsonb(payload),now,'system:'+str(iid)))
            audit(db,users[0],iid,'stock_low_detected',None,payload,'Recorded stock meets configured threshold; no stock movement or device command')
        for user in users:
            prior=db.execute("SELECT 1 FROM flowsync_app.notification_outbox WHERE recipient_id=%s AND incident_id=%s AND kind='routine' AND status<>'superseded' LIMIT 1",(user['id'],iid)).fetchone()
            if prior:continue
            payload={'routine_key':'stock_low:'+chemical,'chemical':chemical,'anchor_id':str(iid),'category':'chemicals'}
            db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'routine',%s)",(uuid4(),user['id'],iid,Jsonb(payload)))
