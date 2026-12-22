"""Per-person preferences, outbox and opt-in Web Push delivery.
Provider acceptance is never presented as device delivery.
"""
import asyncio
import base64
import hashlib
import json
import os
import re
from pathlib import Path
from datetime import datetime,timedelta,timezone
from urllib.parse import urlparse
from uuid import uuid4,UUID
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from cryptography.exceptions import UnsupportedAlgorithm
from accounts import Admin,SignedIn,database
from settings import read_options
router=APIRouter(prefix='/api/v1',tags=['Notifications'])
PUSH_WORKER_RUNNING=False
THAI=timezone(timedelta(hours=7))
IMMEDIATE={'opened','closed','expanded','conflict','recovered','checked','checked_pending_recovery','mismatch','snooze_ended','backup_warning','backup_recovered','recheck_required'}

def delivery_policy(kind,prefs,snooze_until,now,*,category=None):
    if kind in IMMEDIATE:return 'send'
    if kind=='reminder' and snooze_until and snooze_until>now:return 'snoozed'
    if kind in ('routine','routine_digest','record_revised','record_cancelled','calibration_required'):
        if category and category not in prefs.get('routine_categories',['work','water','chemicals','filters']):return 'disabled'
        start,end=prefs.get('quiet_start'),prefs.get('quiet_end')
        if start and end:
            current=now.astimezone(THAI).strftime('%H:%M')
            quiet=start<=current<end if start<end else current>=start or current<end
            if quiet:return 'quiet'
    return 'send'

def validate_subscription(subscription):
    endpoint=subscription.get('endpoint','')
    try:
        url=urlparse(endpoint)
        host=url.hostname or ''
        allowed={'fcm.googleapis.com','updates.push.services.mozilla.com','push.services.mozilla.com'}
        apple = bool(re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+push\.apple\.com',host))
        if url.scheme!='https' or (host not in allowed and not apple) or url.port not in (None,443) or url.username or url.password:
            raise ValueError('Unsupported push provider endpoint')
    except (TypeError, ValueError):
        raise ValueError('Unsupported push provider endpoint') from None
    keys=subscription.get('keys')
    if not isinstance(keys,dict):raise ValueError('Invalid subscription keys')
    for key,expected in [('p256dh',65),('auth',16)]:
        value=keys.get(key,'')
        try:data=base64.urlsafe_b64decode(value+'='*((4-len(value)%4)%4))
        except (ValueError,TypeError):raise ValueError('Invalid subscription key') from None
        if len(data)!=expected:raise ValueError('Invalid subscription key length')
    return endpoint

def push_settings():
    # Supervisor options are non-secret; the private key stays in /data.
    try:
        options = read_options()
        if not isinstance(options, dict): options = {}
    except HTTPException:
        options = {}
    public_override = os.getenv('FLOWSYNC_VAPID_PUBLIC_KEY')
    public = public_override if public_override is not None else options.get('push_public_key', '')
    subject = os.getenv('FLOWSYNC_VAPID_SUBJECT', options.get('push_subject', ''))
    key_file = os.getenv('FLOWSYNC_VAPID_PRIVATE_KEY_FILE', '/data/flowsync-vapid-private.pem')
    if public_override is None and not public:
        try:public=read_vapid_public_key(key_file)
        except (OSError,ValueError,TypeError,UnsupportedAlgorithm):public=''
    enabled_override = os.getenv('FLOWSYNC_PUSH_ENABLED')
    enabled = (enabled_override == 'true') if enabled_override is not None else options.get('push_enabled') is True
    return {'public_key': public if isinstance(public, str) else '',
            'subject': subject if isinstance(subject, str) else '',
            'private_key_file': key_file, 'enabled': enabled}


def public_vapid_key(private):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
        raise ValueError('Invalid VAPID private key')
    public=private.public_key().public_bytes(serialization.Encoding.X962,serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(public).rstrip(b'=').decode('ascii')


def read_vapid_public_key(path):
    from cryptography.hazmat.primitives import serialization
    with open(path, 'rb') as key_file:
        pem=key_file.read(65537)
    if len(pem)>65536:raise ValueError('Invalid VAPID private key')
    return public_vapid_key(serialization.load_pem_private_key(pem,password=None))


@router.get('/admin/push/key')
def admin_push_key(admin:Admin):
    try:
        public=read_vapid_public_key(push_settings()['private_key_file'])
    except FileNotFoundError:
        public=None
    except (OSError,ValueError,TypeError,UnsupportedAlgorithm):
        raise HTTPException(409,'Existing push key cannot be read; administrator review required') from None
    with database() as db:
        existing=db.execute('SELECT 1 FROM flowsync_app.push_subscriptions LIMIT 1').fetchone() is not None
    return {'public_key':public,'recovery_required':public is None and existing}


class PushKeyInitialize(BaseModel):reauth_token:str

@router.post('/admin/push/key',status_code=201)
def initialize_push_key(body:PushKeyInitialize,admin:Admin):
    from business import audit,require_reauth
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        db.execute('SELECT pg_advisory_xact_lock(60415003)')
        if PUSH_WORKER_RUNNING or push_settings()['enabled']:
            raise HTTPException(409,'Turn off the push worker before initializing its key')
        if db.execute('SELECT 1 FROM flowsync_app.push_subscriptions LIMIT 1').fetchone():
            raise HTTPException(409,'Existing subscriptions require recovery of the original push key')
        private=ec.generate_private_key(ec.SECP256R1())
        pem=private.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        path=push_settings()['private_key_file']
        try:
            descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
        except FileExistsError:
            raise HTTPException(409,'A push key already exists and will not be replaced') from None
        except OSError:
            raise HTTPException(503,'Cannot create private push key') from None
        try:
            with os.fdopen(descriptor,'wb') as key_file:
                key_file.write(pem)
                key_file.flush()
                os.fsync(key_file.fileno())
        except OSError:
            # A partially written key is deliberately left in place to prevent
            # accidental replacement; administrator review is required.
            raise HTTPException(503,'Cannot finish private push key; administrator review required') from None
        public=public_vapid_key(private)
        audit(db,admin,None,'push_key_initialized',None,{'created':True})
    return {'public_key':public,'worker_enabled':push_settings()['enabled'],'delivery_verified':False}


def push_configured():
    config = push_settings()
    try:
        subject = config['subject'].strip()
        uri = urlparse(subject)
        if uri.scheme == 'mailto':
            if uri.netloc or uri.query or uri.fragment or not re.fullmatch(r'[^\s@]+@[^\s@]+', uri.path):
                return False
        elif uri.scheme == 'https':
            if not uri.hostname or uri.username or uri.password or uri.port not in (None, 443):
                return False
        else:
            return False
        encoded = config['public_key'].strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]+={0,2}', encoded):
            return False
        public = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
        path = Path(config['private_key_file'])
        with path.open('rb') as key_file:
            pem = key_file.read(65537)
        if len(pem) > 65536:
            return False
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        private = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
            return False
        expected = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return public == expected
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        return False

@router.get('/push/config')
def push_config(user:SignedIn):
    with database() as db:count=db.execute('SELECT count(*) AS count FROM flowsync_app.push_subscriptions WHERE user_id=%s AND active',(user['id'],)).fetchone()['count']
    config=push_settings();configured=push_configured()
    return {'configured':configured,'public_key':config['public_key'] if configured else None,'active_subscriptions':count,'worker_enabled':config['enabled'],'worker_running':PUSH_WORKER_RUNNING,'device_delivery_verified':False}

class SubscriptionInput(BaseModel):subscription:dict
@router.post('/push/subscriptions')
def subscribe(body:SubscriptionInput,user:SignedIn):
    if not push_configured():raise HTTPException(503,'VAPID keys and sender identity must be configured')
    try:endpoint=validate_subscription(body.subscription)
    except ValueError as e:raise HTTPException(422,str(e)) from None
    digest=hashlib.sha256(endpoint.encode()).hexdigest()
    with database() as db:
        result=db.execute('INSERT INTO flowsync_app.push_subscriptions(id,user_id,endpoint_hash,subscription) VALUES(%s,%s,%s,%s) ON CONFLICT(endpoint_hash) DO UPDATE SET subscription=excluded.subscription,active=true WHERE flowsync_app.push_subscriptions.user_id=excluded.user_id RETURNING id,active',(uuid4(),user['id'],digest,Jsonb(body.subscription))).fetchone()
        if not result:raise HTTPException(409,'Subscription belongs to a different account; unsubscribe this browser before switching')
    return {**result,'provider_acceptance_is_not_device_delivery':True}

class UnsubscribeInput(BaseModel):id:UUID
@router.post('/push/unsubscribe')
def unsubscribe(body:UnsubscribeInput,user:SignedIn):
    with database() as db:db.execute('UPDATE flowsync_app.push_subscriptions SET active=false WHERE id=%s AND user_id=%s',(body.id,user['id']))
    return {'active':False}

class PreferencesInput(BaseModel):
    quiet_start:str|None=None
    quiet_end:str|None=None
    routine_categories:list[str]=Field(default_factory=lambda:['work','water','chemicals','filters'])
@router.put('/notification-preferences')
def preferences(body:PreferencesInput,user:SignedIn):
    if (body.quiet_start is None)!=(body.quiet_end is None):raise HTTPException(422,'Both quiet times required')
    if body.quiet_start:
        if not all(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',v or '') for v in (body.quiet_start,body.quiet_end)) or body.quiet_start==body.quiet_end:raise HTTPException(422,'Quiet times must be valid and different')
    if set(body.routine_categories)-{'work','water','chemicals','filters'}:raise HTTPException(422,'Unknown routine category')
    with database() as db:db.execute('INSERT INTO flowsync_app.notification_preferences(user_id,value) VALUES(%s,%s) ON CONFLICT(user_id) DO UPDATE SET value=excluded.value',(user['id'],Jsonb(body.model_dump())))
    return body

@router.get('/notifications')
def notifications(user:SignedIn):
    with database() as db:
        rows=db.execute('SELECT id,incident_id,kind,payload,status,created_at FROM flowsync_app.notification_outbox WHERE recipient_id=%s ORDER BY created_at DESC LIMIT 200',(user['id'],)).fetchall()
        p=db.execute('SELECT value FROM flowsync_app.notification_preferences WHERE user_id=%s',(user['id'],)).fetchone()
    return {'notifications':rows,'preferences':p['value'] if p else {},'device_delivery_verified':False}

class SnoozeInput(BaseModel):until:datetime
@router.post('/incidents/{incident_id}/snooze')
def snooze(incident_id:UUID,body:SnoozeInput,user:SignedIn):
    if body.until.tzinfo is None or body.until<=datetime.now(timezone.utc):raise HTTPException(422,'Future time with timezone required')
    with database() as db:
        row=db.execute("SELECT payload FROM flowsync_app.records WHERE id=%s AND kind='incident' AND payload->>'status'='open'",(incident_id,)).fetchone()
        if not row:raise HTTPException(409,'Incident is not open')
        if row['payload'].get('type') in ('filter_due','stock_low','calibration_missing'):raise HTTPException(409,'Routine notices use personal quiet hours and category preferences')
        db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE recipient_id=%s AND incident_id=%s AND kind='reminder' AND status NOT IN ('provider_accepted','superseded')",(user['id'],incident_id))
        db.execute('INSERT INTO flowsync_app.incident_snoozes(user_id,incident_id,until_at,resumed) VALUES(%s,%s,%s,false) ON CONFLICT(user_id,incident_id) DO UPDATE SET until_at=excluded.until_at,resumed=false',(user['id'],incident_id,body.until))
    return {'until':body.until,'incident_remains_open':True,'pump_readiness_unchanged':True}

@router.post('/incidents/{incident_id}/acknowledge')
def acknowledge(incident_id:UUID,user:SignedIn):
    with database() as db:
        row=db.execute("SELECT payload FROM flowsync_app.records WHERE id=%s AND kind='incident' FOR UPDATE",(incident_id,)).fetchone()
        if not row:raise HTTPException(404,'Incident not found')
        if row['payload'].get('status')!='open':raise HTTPException(409,'Incident is not open')
        if row['payload'].get('type') in ('filter_due','stock_low','calibration_missing'):raise HTTPException(409,'Review routine notice status in the app')
        if row['payload'].get('type')=='sensor_unknown' and row['payload'].get('pump_recovery_id'):
            raise HTTPException(409,'Sensor check is recorded; pump recovery remains unconfirmed by the controller')
        p={**row['payload'],'responsible_user_id':user['id'],'acknowledged_at':datetime.now(timezone.utc).isoformat()}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1 WHERE id=%s',(Jsonb(p),incident_id))
        from business import audit
        audit(db,user,incident_id,'incident_acknowledged',row['payload'],p,'Member accepted responsibility; incident remains open')
    return {'responsible_user_id':user['id'],'incident_status':p.get('status'),'acknowledgement_does_not_close':True}

def enqueue_reminders(db,now):
    settings=db.execute("SELECT value FROM flowsync_app.settings WHERE key='notifications'").fetchone()
    intervals=settings['value'].get('repeat_minutes',{}) if settings else {}
    for row in db.execute("SELECT id,payload FROM flowsync_app.records WHERE kind='incident' AND payload->>'status'='open'").fetchall():
        incident=row['payload'];minutes=intervals.get(incident.get('type'))
        if incident.get('type') in ('filter_due','calibration_missing','stock_low'):continue  # Routine category/quiet policy, not an urgent incident.
        for recipient in incident.get('recipients',[]):
            snooze=db.execute('SELECT until_at,resumed FROM flowsync_app.incident_snoozes WHERE user_id=%s AND incident_id=%s',(recipient,row['id'])).fetchone()
            if snooze and snooze['until_at']>now:continue
            kind=None
            if snooze and not snooze['resumed']:
                kind='snooze_ended';db.execute('UPDATE flowsync_app.incident_snoozes SET resumed=true WHERE user_id=%s AND incident_id=%s',(recipient,row['id']))
            elif minutes and minutes>0:
                last=db.execute("SELECT max(created_at) AS created FROM flowsync_app.notification_outbox WHERE recipient_id=%s AND incident_id=%s AND kind IN ('opened','reminder','snooze_ended')",(recipient,row['id'])).fetchone()['created']
                if not last or (now-last).total_seconds()>=minutes*60:kind='reminder'
            if kind:db.execute('INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',(uuid4(),recipient,row['id'],kind,Jsonb({'incident_type':incident.get('type'),'point':incident.get('point'),'results':incident.get('last_results'),'incident_status':'open'})))

def quiet_end(prefs,now):
    end=prefs.get('quiet_end')
    if not end:return now+timedelta(minutes=1)
    hour,minute=map(int,end.split(':'))
    local=now.astimezone(THAI);result=local.replace(hour=hour,minute=minute,second=0,microsecond=0)
    if result<=local:result+=timedelta(days=1)
    return result.astimezone(timezone.utc)

def routine_relevant(db,event,prefs):
    current=db.execute('SELECT cancelled,payload FROM flowsync_app.records WHERE id=%s',(event['incident_id'],)).fetchone()
    allowed=event['payload'].get('category') in prefs.get('routine_categories',['work','water','chemicals','filters'])
    from schedules import routine_still_due
    return bool(allowed and routine_recipient_allowed(db,event) and routine_still_due(db,event['payload']) and routine_source_relevant(event,current))

def routine_source_relevant(event,current):
    return bool(current and not current['cancelled'] and (event['payload'].get('routine_key') or current['payload'].get('status') not in ('completed','closed','cancelled')))

def routine_recipient_allowed(db,event):
    if not str(event['payload'].get('routine_key','')).startswith(('calibration_expired:','calibration_missing:')):return True
    return db.execute("SELECT 1 FROM flowsync_app.users WHERE id=%s AND active AND role='admin'",(event['recipient_id'],)).fetchone() is not None

def digest_due_routines(db,now):
    due=db.execute("SELECT * FROM flowsync_app.notification_outbox WHERE kind='routine' AND status='deferred' AND next_attempt_at<=%s ORDER BY recipient_id,created_at",(now,)).fetchall()
    groups={}
    for event in due:
        pref=db.execute('SELECT value FROM flowsync_app.notification_preferences WHERE user_id=%s',(event['recipient_id'],)).fetchone()
        prefs=pref['value'] if pref else {}
        relevant=routine_relevant(db,event,prefs)
        db.execute('UPDATE flowsync_app.notification_outbox SET status=%s WHERE id=%s',('included_digest' if relevant else 'superseded',event['id']))
        if relevant:groups.setdefault(event['recipient_id'],[]).append(event)
    for recipient,events in groups.items():
        db.execute("INSERT INTO flowsync_app.notification_outbox(id,recipient_id,incident_id,kind,payload) VALUES(%s,%s,%s,'routine_digest',%s)",(uuid4(),recipient,events[0]['incident_id'],Jsonb({'count':len(events),'links':list(dict.fromkeys(str(e['incident_id']) for e in events)),'source_event_ids':[str(e['id']) for e in events]})))

def recover_legacy_digest_sources(db,event):
    """Recover only an unambiguous one-event-per-link legacy digest."""
    payload=event['payload'];links=payload.get('links');count=payload.get('count')
    if not isinstance(links,list) or type(count) is not int or count<=0 or len(links)!=count or any(not isinstance(link,str) for link in links) or len(set(links))!=count:
        return None
    rows=db.execute("""SELECT id,incident_id FROM flowsync_app.notification_outbox
        WHERE recipient_id=%s AND kind='routine' AND status='included_digest'
        AND incident_id::text=ANY(%s) AND created_at<=%s ORDER BY created_at,id""",(event['recipient_id'],links,event['created_at'])).fetchall()
    previous=db.execute("""SELECT payload FROM flowsync_app.notification_outbox
        WHERE recipient_id=%s AND kind='routine_digest' AND id<>%s""",(event['recipient_id'],event['id'])).fetchall()
    claimed=set()
    for other in previous:
        if not isinstance(other['payload'],dict):return None
        other_ids=other['payload'].get('source_event_ids')
        if other_ids is not None:
            if not isinstance(other_ids,list) or any(not isinstance(i,str) for i in other_ids) or len(set(other_ids))!=len(other_ids) or type(other['payload'].get('count')) is not int or other['payload']['count']!=len(other_ids):return None
            claimed.update(other_ids)
            continue
        other_links=other['payload'].get('links')
        if not isinstance(other_links,list) or any(not isinstance(link,str) for link in other_links):return None
        if set(other_links)&set(links):return None
    rows=[row for row in rows if str(row['id']) not in claimed]
    if len(rows)!=count or {str(row['incident_id']) for row in rows}!=set(links):return None
    return [str(row['id']) for row in rows]

def send_web_push(**kwargs):
    """Send only to a validated provider and never follow HTTP redirects."""
    import requests
    from pywebpush import webpush

    validate_subscription(kwargs['subscription_info'])

    class NoRedirectSession(requests.Session):
        def request(self, method, url, **options):
            options['allow_redirects'] = False
            return super().request(method, url, **options)

    with NoRedirectSession() as session:
        return webpush(requests_session=session, **kwargs)


def deliver_pending(sender=None):
    if not push_configured():return
    config=push_settings()
    if sender is None:sender=send_web_push
    with database() as db:
        db.execute('SELECT pg_advisory_xact_lock(60415002)')
        now=datetime.now(timezone.utc);enqueue_reminders(db,now);digest_due_routines(db,now)
        events=db.execute("""SELECT n.* FROM flowsync_app.notification_outbox n JOIN flowsync_app.users u ON u.id=n.recipient_id
            WHERE n.status IN ('pending','no_subscription','deferred','partial','retrying') AND u.active AND n.next_attempt_at<=%s
            AND EXISTS(SELECT 1 FROM flowsync_app.push_subscriptions s WHERE s.user_id=n.recipient_id AND s.active)
            ORDER BY CASE WHEN n.kind IN ('closed','expanded','conflict','mismatch') THEN 0 ELSE 1 END,n.created_at DESC LIMIT 100""",(now,)).fetchall()
        for event in events:
            current=db.execute('SELECT payload,cancelled FROM flowsync_app.records WHERE id=%s',(event['incident_id'],)).fetchone()
            pref=db.execute('SELECT value FROM flowsync_app.notification_preferences WHERE user_id=%s',(event['recipient_id'],)).fetchone();preferences=pref['value'] if pref else {}
            if event['kind']=='routine_digest':
                if 'source_event_ids' not in event['payload']:
                    recovered=recover_legacy_digest_sources(db,event)
                    if recovered is None:
                        db.execute("UPDATE flowsync_app.notification_outbox SET status='needs_review' WHERE id=%s",(event['id'],));continue
                    event['payload']={**event['payload'],'source_event_ids':recovered,'source_recovery':'unambiguous'}
                    db.execute('UPDATE flowsync_app.notification_outbox SET payload=%s WHERE id=%s',(Jsonb(event['payload']),event['id']))
                ids=event['payload'].get('source_event_ids')
                if not isinstance(ids,list) or not ids or any(not isinstance(value,str) for value in ids) or len(set(ids))!=len(ids) or type(event['payload'].get('count')) is not int or event['payload']['count']!=len(ids):
                    db.execute("UPDATE flowsync_app.notification_outbox SET status='needs_review' WHERE id=%s",(event['id'],));continue
                sources=db.execute("SELECT * FROM flowsync_app.notification_outbox WHERE id::text=ANY(%s) AND recipient_id=%s AND kind='routine' AND status='included_digest' ORDER BY created_at,id",(ids,event['recipient_id'])).fetchall()
                if len(sources)!=len(ids):
                    db.execute("UPDATE flowsync_app.notification_outbox SET status='needs_review' WHERE id=%s",(event['id'],));continue
                relevant=[source for source in sources if routine_relevant(db,source,preferences)]
                relevant_ids={source['id'] for source in relevant}
                for source in sources:
                    if source['id'] not in relevant_ids:
                        db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE id=%s",(source['id'],))
                if not relevant:
                    db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE id=%s",(event['id'],));continue
                event['incident_id']=relevant[0]['incident_id']
                event['payload']={**event['payload'],
                    'original_count':event['payload'].get('original_count',event['payload']['count']),
                    'original_links':event['payload'].get('original_links',event['payload'].get('links',[])),
                    'original_source_event_ids':event['payload'].get('original_source_event_ids',event['payload']['source_event_ids']),
                    'count':len(relevant),'links':list(dict.fromkeys(str(source['incident_id']) for source in relevant)),
                    'source_event_ids':[str(source['id']) for source in relevant]}
                db.execute('UPDATE flowsync_app.notification_outbox SET incident_id=%s,payload=%s WHERE id=%s',(event['incident_id'],Jsonb(event['payload']),event['id']))
            if event['kind']=='checked' and event['payload'].get('incident_type')=='tank500_signal' and db.execute("SELECT 1 FROM flowsync_app.records WHERE kind='incident' AND NOT cancelled AND payload->>'type'='tank500_signal' AND payload->>'status'='open' AND id<>%s LIMIT 1",(event['incident_id'],)).fetchone():
                db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE id=%s",(event['id'],));continue
            if event['kind']=='closed' and current and current['payload'].get('closure_invalidated_by'):
                db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE id=%s",(event['id'],));continue
            if event['kind'] in ('opened','expanded','conflict','recheck_required','reminder','snooze_ended') and current and (current['cancelled'] or current['payload'].get('status')=='closed'):
                db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE id=%s",(event['id'],));continue
            if event['kind']=='routine':
                from schedules import routine_still_due
                if not routine_recipient_allowed(db,event) or not routine_still_due(db,event['payload']) or not routine_source_relevant(event,current):
                    db.execute("UPDATE flowsync_app.notification_outbox SET status='superseded' WHERE id=%s",(event['id'],));continue
            snooze=db.execute('SELECT until_at FROM flowsync_app.incident_snoozes WHERE user_id=%s AND incident_id=%s',(event['recipient_id'],event['incident_id'])).fetchone()
            policy=delivery_policy(event['kind'],preferences,snooze['until_at'] if snooze else None,now,category=event['payload'].get('category'))
            if policy=='disabled':
                db.execute("UPDATE flowsync_app.notification_outbox SET status='disabled_by_preference' WHERE id=%s",(event['id'],));continue
            if policy!='send':
                next_at=snooze['until_at'] if policy=='snoozed' else quiet_end(preferences,now)
                db.execute("UPDATE flowsync_app.notification_outbox SET status='deferred',next_attempt_at=%s WHERE id=%s",(next_at,event['id']));continue
            subscriptions=db.execute('SELECT * FROM flowsync_app.push_subscriptions WHERE user_id=%s AND active',(event['recipient_id'],)).fetchall()
            if not subscriptions:
                db.execute("UPDATE flowsync_app.notification_outbox SET status='no_subscription' WHERE id=%s",(event['id'],))
                continue
            accepted=0;expired=0;retry=False
            body='มีข้อมูลเหตุล่าสุด กรุณาเปิดแอปตรวจสถานะและผู้รับผิดชอบ'
            if event['kind']=='closed':
                results=event['payload'].get('results',{})
                body='ปิดเหตุ '+{'raw':'น้ำดิบ','tank2000':'แทงค์ 2,000 ลิตร','kitchen':'ก๊อกครัว','basin':'อ่างล้างหน้าชั้น 1'}.get(event['payload'].get('point'),'ตามจุดในประวัติ')+' · ผลตรวจซ้ำ: '+' · '.join(str(k)+' '+str(v.get('value'))+' '+str(v.get('unit') or '') for k,v in results.items())
                inspector=db.execute('SELECT email FROM flowsync_app.users WHERE id=%s',(event['payload'].get('inspector_id'),)).fetchone()
                if inspector:body+=' · ผู้ตรวจ '+inspector['email']
            elif event['kind']=='checked_pending_recovery':
                body='ผู้ใช้ตรวจเซนเซอร์หน้างานแล้ว · เหตุเซนเซอร์ปิด · ปั๊มยังไม่ยืนยันว่าพร้อมและรอ controller ยืนยัน'
                inspector=db.execute('SELECT email FROM flowsync_app.users WHERE id=%s',(event['payload'].get('inspector_id'),)).fetchone()
                if inspector:body+=' · ผู้ตรวจ '+inspector['email']
            elif event['payload'].get('incident_type')=='sensor_unknown':
                chemical={'alum':'สารส้ม','chlorine':'คลอรีน','soda':'โซดาแอช'}.get(event['payload'].get('chemical'),'ตามรายการ')
                body='สัญญาณเซนเซอร์'+chemical+'ไม่ทราบ/เก่า · เหตุยังเปิด · การป้องกันปั๊มจาก controller ยังไม่ยืนยัน · โปรดตรวจสถานะหน้างาน'
            elif event['payload'].get('incident_type')=='tank500_signal':
                if event['kind']=='checked':body='มีการตรวจหน้างานและสัญญาณถัง 500 ลิตรกลับมาสอดคล้องกัน ไม่ได้ยืนยันสถานะปั๊ม'
                elif current and current['payload'].get('last_signal_state')=='available':body='สัญญาณถัง 500 ลิตรที่อ่านล่าสุดสอดคล้องกัน แต่เหตุยังเปิดและรอตรวจหน้างาน'
                else:body='ผู้ดูแลโปรดตรวจสัญญาณถัง 500 ลิตร: จุดบนหรือจุดล่างไม่พร้อมหรือขัดกัน ระดับน้ำยังไม่ทราบ เหตุยังเปิดและรอตรวจหน้างาน'
            elif event['kind'] in ('opened','expanded','conflict') and event['payload'].get('point'):
                point={'raw':'น้ำดิบ','tank2000':'แทงค์ 2,000 ลิตร','kitchen':'ก๊อกครัว','basin':'อ่างล้างหน้าชั้น 1'}.get(event['payload']['point'],event['payload']['point'])
                prefix='ผลขัดแย้ง ต้องตรวจซ้ำ' if event['kind']=='conflict' else 'เพิ่มค่าผิดปกติ' if event['kind']=='expanded' else 'ผลตรวจนอกเกณฑ์'
                body=prefix+' · '+point+' · '+' · '.join(str(k)+' '+str(v.get('value'))+' '+str(v.get('unit') or 'ไม่ทราบหน่วย') for k,v in event['payload'].get('results',{}).items())
            elif event['kind']=='recheck_required':
                body='หลักฐานปิดเหตุถูกแก้หรือยกเลิก ต้องตรวจซ้ำใหม่ ณจุด '+str(event['payload'].get('point',''))+' · '+str(event['payload'].get('reason',''))
            elif event['kind'] in ('backup_warning','backup_recovered'):
                body='สำรองชุดใหม่และตรวจไฟล์แล้ว · ยังไม่ใช่ผลกู้คืนระบบจริง' if event['kind']=='backup_recovered' else 'ผู้ดูแลโปรดตรวจการสำรอง: ล้มเหลว/ล้าหลัง/ยังไม่ทราบผล งานบันทึกยังทำต่อได้ และเก็บชุดสำรองเดิมไว้'
                if event['payload'].get('backup_status')=='retention_warning':body='ชุดสำรองใหม่สร้างและตรวจไฟล์แล้ว แต่จัดการชุดเก่าตามนโยบายไม่ครบ ผู้ดูแลโปรดตรวจปลายทาง'
            elif event['kind']=='calibration_required':
                body='พบอัตราจ่ายปั๊มคลาดเคลื่อน: '+{'alum':'สารส้ม','chlorine':'คลอรีน','soda':'โซดาแอช'}.get(event['payload'].get('chemical'),'ตามประวัติ')+' · ระงับคาดการณ์และเปิดงานสอบเทียบใหม่ ไม่สั่งปั๊ม'
            elif event['kind'] in ('record_cancelled','record_revised'):
                body=('ยกเลิกบันทึกพร้อมเหตุผล: ' if event['kind']=='record_cancelled' else 'แก้บันทึกพร้อมเหตุผล: ')+str(event['payload'].get('reason',''))+' · ปรับข้อมูลที่เกี่ยวข้องแล้ว ไม่ส่งคำสั่งย้อนอุปกรณ์'
            elif event['kind']=='routine':
                from filter_rules import ASSETS
                parts=event['payload'].get('routine_key','').split(':')
                if parts[0]=='filter_due':body='ถึงเกณฑ์ดูแล '+ASSETS.get(parts[-1],'กรอง')+' · เปิดแอปตรวจเวลาและปริมาณที่ยืนยัน'
                elif parts[0]=='calibration_expired':body='อัตราสอบเทียบปั๊ม'+{'alum':'สารส้ม','chlorine':'คลอรีน','soda':'โซดาแอช'}.get(parts[-1],'ตามรายการ')+' หมดรอบ · ยังคาดการณ์คงเหลือไม่ได้ กรุณาตรวจสอบเทียบ'
                elif parts[0]=='calibration_missing':body='ปั๊ม'+{'alum':'สารส้ม','chlorine':'คลอรีน'}.get(parts[-1],'ตามรายการ')+' ยังไม่มีอัตราสอบเทียบที่ยืนยัน · ยังคาดการณ์คงเหลือไม่ได้'
                elif parts[0]=='stock_low':body='สต็อก'+{'alum':'สารส้ม','chlorine':'คลอรีน','soda':'โซดาแอช'}.get(parts[-1],'ตามรายการ')+' อาจถึงเกณฑ์ขั้นต่ำ · เปิดแอปตรวจยอดและหลักฐานล่าสุด'
                else:
                    label=('ตรวจน้ำ '+{'raw':'น้ำดิบ','tank2000':'แทงค์ 2,000 ลิตร','outlets':'ปลายทางสองก๊อก'}.get(parts[-1],'ตามรอบ')) if parts[0]=='inspection' else 'ล้าง '+ASSETS.get(parts[-1],'กรองตามรอบ')
                    body='ถึงรอบ'+label+' กรุณาเปิดแอปตรวจรายการค้างและกำหนดจริง'
            elif event['kind']=='routine_digest':body='งานทั่วไปที่ยังค้าง '+str(event['payload'].get('count',0))+' รายการ เปิดแอปดูสรุป'
            for sub in subscriptions:
                previous=db.execute('SELECT status,attempts FROM flowsync_app.notification_deliveries WHERE notification_id=%s AND subscription_id=%s',(event['id'],sub['id'])).fetchone()
                if previous and previous['status']=='provider_accepted':accepted+=1;continue
                if previous and previous['attempts']>=3:continue
                state='error';attempt=(previous['attempts'] if previous else 0)+1
                try:
                    sender(subscription_info=sub['subscription'],data=json.dumps({'title':'FlowSync · อัปเดตเหตุระบบน้ำ','body':body,'incident_id':str(event['incident_id']),'notification_id':str(event['id']),'kind':event['kind']},ensure_ascii=False),vapid_private_key=config['private_key_file'],vapid_claims={'sub':config['subject']},ttl=3600,timeout=10)
                    state='provider_accepted';accepted+=1
                except Exception as e:
                    if getattr(e,'status_code',None) in (404,410):
                        db.execute('UPDATE flowsync_app.push_subscriptions SET active=false WHERE id=%s',(sub['id'],));state='expired';expired+=1
                    elif attempt<3:retry=True
                db.execute('INSERT INTO flowsync_app.notification_deliveries(notification_id,subscription_id,status,attempts) VALUES(%s,%s,%s,1) ON CONFLICT(notification_id,subscription_id) DO UPDATE SET status=excluded.status,attempts=flowsync_app.notification_deliveries.attempts+1,updated_at=now()',(event['id'],sub['id'],state))
            any_expired=db.execute("SELECT 1 FROM flowsync_app.notification_deliveries WHERE notification_id=%s AND status='expired' LIMIT 1",(event['id'],)).fetchone() is not None
            result='no_subscription' if expired==len(subscriptions) else 'provider_accepted' if accepted==len(subscriptions) and not any_expired else ('partial' if accepted else 'retrying') if retry else 'partial_failed' if accepted else 'failed'
            db.execute('UPDATE flowsync_app.notification_outbox SET status=%s,next_attempt_at=%s WHERE id=%s',(result,now+timedelta(seconds=60),event['id']))

async def push_loop():
    global PUSH_WORKER_RUNNING
    if not push_settings()['enabled']:return
    PUSH_WORKER_RUNNING=True
    try:
        while True:
            try:await asyncio.to_thread(deliver_pending)
            except Exception as e:
                import logging
                logging.getLogger('uvicorn.error').warning('Push delivery unavailable (%s)',type(e).__name__)
            await asyncio.sleep(15)
    finally:
        PUSH_WORKER_RUNNING=False
