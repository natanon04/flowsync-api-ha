"""Routine filter-due notifications; never starts work or device commands."""
import json
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb


def cycle_key(item):
    policy = item.get('policy') or {}
    return json.dumps([item['id'], item.get('last_full_change_id'), policy.get('installed_at'), policy.get('date_confidence')], separators=(',', ':'), ensure_ascii=False)


def enqueue_due(db, filters, users):
    if not users:
        return
    from business import audit
    now = datetime.now(timezone.utc)
    current = {item['id']: item for item in filters}
    existing = db.execute("SELECT id,user_id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'type'='filter_due' AND payload->>'status'='open' FOR UPDATE").fetchall()
    open_by_asset = {}
    for row in existing:
        before = row['payload']
        item = current.get(before.get('asset'))
        if item and item.get('status') == 'due' and before.get('cycle_key') == cycle_key(item) and before.get('asset') not in open_by_asset:
            open_by_asset[before['asset']] = row
            continue
        # A changed criterion does not prove that maintenance was completed.
        after = {**before, 'status': 'closed', 'closed_at': now.isoformat(), 'resolution': 'condition_changed', 'maintenance_confirmed': False}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s', (Jsonb(after), row['id']))
        audit(db, users[0], row['id'], 'filter_due_condition_changed', before, after, 'Due condition or replacement baseline changed; no maintenance inferred')
    for item in filters:
        if item.get('status') != 'due':
            continue
        row = open_by_asset.get(item['id'])
        if row:
            iid = row['id']
        else:
            iid = uuid4()
            policy=item.get('policy') or {}
            snapshot={'time_status':item.get('time_status'),'due_at':item.get('due_at'),'interval_days':policy.get('interval_days'),'volume_status':item.get('volume_status'),'confirmed_liters':item.get('confirmed_liters'),'max_liters':policy.get('max_liters'),'volume_history_complete':item.get('volume_history_complete'),'volume_uncertain':item.get('volume_uncertain')}
            payload = {'type': 'filter_due', 'asset': item['id'], 'status': 'open', 'opened_at': now.isoformat(), 'cycle_key': cycle_key(item), 'due_snapshot':snapshot, 'maintenance_confirmed': False, 'actor_source': 'due_worker'}
            db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'incident',%s,%s,%s,%s)", (iid, users[0]['id'], Jsonb(payload), now, 'system:'+str(iid)))
            audit(db, users[0], iid, 'filter_due_detected', None, payload, 'Derived from configured age or confirmed volume; no device command')
        for user in users:
            existing_event=db.execute("SELECT 1 FROM flowsync_app.notification_outbox WHERE incident_id=%s AND recipient_id=%s AND kind='routine' AND status<>'superseded' LIMIT 1",(iid,user['id'])).fetchone()
            if existing_event:
                continue
            payload = {'routine_key': 'filter_due:'+item['id'], 'cycle_key': cycle_key(item), 'anchor_id': str(iid), 'category': 'filters', 'asset': item['id']}
            db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'routine',%s)", (uuid4(), user['id'], iid, Jsonb(payload)))


def still_due(db, payload, filters):
    asset = payload.get('asset')
    item = next((f for f in filters if f['id'] == asset), None)
    if not item or item.get('status') != 'due' or cycle_key(item) != payload.get('cycle_key'):
        return False
    row = db.execute("SELECT 1 FROM flowsync_app.records WHERE id::text=%s AND kind='incident' AND payload->>'type'='filter_due' AND payload->>'status'='open' AND NOT cancelled", (payload.get('anchor_id'),)).fetchone()
    return row is not None
