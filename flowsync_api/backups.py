"""Encrypted consistent schema snapshots. No backup target is assumed configured."""
import base64
import hashlib
import io
import json
import os
from datetime import datetime,timezone
from pathlib import Path
from uuid import uuid4
import pyzipper
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel
from psycopg import sql
from psycopg.types.json import Jsonb
from accounts import Admin,database
from business import require_reauth
from settings import on_network_storage,storage_settings
router=APIRouter(prefix='/api/v1',tags=['Encrypted backup'])

def default_json(v):
    if isinstance(v,datetime):return v.isoformat()
    return str(v)

def encrypt_snapshot(snapshot,key):
    if len(key)<32:raise ValueError('Backup key must have at least 32 bytes')
    buffer=io.BytesIO()
    with pyzipper.AESZipFile(buffer,'w',compression=pyzipper.ZIP_DEFLATED,encryption=pyzipper.WZ_AES) as z:
        z.setpassword(key)
        z.writestr('snapshot.json',json.dumps(snapshot,ensure_ascii=False,default=default_json))
    return buffer.getvalue()

def decrypt_snapshot(data,key):
    with pyzipper.AESZipFile(io.BytesIO(data)) as z:
        z.setpassword(key);snapshot=json.loads(z.read('snapshot.json'))
    if snapshot.get('format')!='flowsync-backup-v1':raise ValueError('Unknown backup format')
    return snapshot

def capture_snapshot(db):
    db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    names=[r['table_name'] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='flowsync_app' AND table_type='BASE TABLE' ORDER BY table_name").fetchall()]
    tables={name:db.execute(sql.SQL('SELECT * FROM flowsync_app.{}').format(sql.Identifier(name))).fetchall() for name in names}
    return {'format':'flowsync-backup-v1','schema_version':2,'created_at':datetime.now(timezone.utc).isoformat(),'tables':tables,'photos':'Stored transactionally inside record payloads; same database snapshot.'}

def restore_snapshot(db,snapshot):
    """Restore is deliberately restricted to a fresh, explicitly named restore-test DB."""
    with db.transaction():
        _restore_snapshot(db,snapshot)

def _restore_snapshot(db,snapshot):
    name=db.execute('SELECT current_database() AS name').fetchone()['name']
    if not name.startswith('flowsync_restore_'):raise ValueError('Restore target must be a separate flowsync_restore_* database')
    known={r['table_name'] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='flowsync_app' AND table_type='BASE TABLE'").fetchall()}
    tables=snapshot['tables']
    if not isinstance(tables,dict) or set(tables)!=known:raise ValueError('Backup tables must match the restore schema exactly')
    dependencies={name:set() for name in tables}
    for r in db.execute("SELECT tc.table_name,ccu.table_name AS parent FROM information_schema.table_constraints tc JOIN information_schema.constraint_column_usage ccu ON tc.constraint_name=ccu.constraint_name AND tc.constraint_schema=ccu.constraint_schema WHERE tc.constraint_type='FOREIGN KEY' AND tc.table_schema='flowsync_app'").fetchall():
        if r['table_name'] in dependencies and r['parent'] in tables:dependencies[r['table_name']].add(r['parent'])
    order=[];remaining=set(tables)
    while remaining:
        ready=sorted(t for t in remaining if not dependencies[t]&remaining)
        if not ready:raise ValueError('Cyclic restore dependencies require explicit migration support')
        order.extend(ready);remaining-=set(ready)
    db.execute(sql.SQL('TRUNCATE {} RESTART IDENTITY CASCADE').format(sql.SQL(',').join(sql.Identifier('flowsync_app',name) for name in order)))
    for table in order:
        types={r['column_name']:r for r in db.execute("SELECT column_name,data_type,is_identity FROM information_schema.columns WHERE table_schema='flowsync_app' AND table_name=%s",(table,)).fetchall()}
        for row in tables[table]:
            if not isinstance(row,dict) or set(row)!=set(types):raise ValueError('Backup column does not match schema')
            columns=list(row)
            values=[Jsonb(row[c]) if types[c]['data_type']=='jsonb' else row[c] for c in columns]
            query=sql.SQL('INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({})').format(sql.Identifier('flowsync_app',table),sql.SQL(',').join(map(sql.Identifier,columns)),sql.SQL(',').join(sql.Placeholder() for _ in columns))
            db.execute(query,values)
        for column,info in types.items():
            if info['is_identity']=='YES':
                sequence=db.execute('SELECT pg_get_serial_sequence(%s,%s) AS name',('flowsync_app.'+table,column)).fetchone()['name']
                maximum=db.execute(sql.SQL('SELECT max({}) AS maximum FROM {}').format(sql.Identifier(column),sql.Identifier('flowsync_app',table))).fetchone()['maximum']
                if maximum is not None:db.execute('SELECT setval(%s,%s,true)',(sequence,maximum))

def write_stream_snapshot(db,target,key,*,push_key_path=None):
    if len(key)<32:raise ValueError('Backup key must have at least 32 bytes')
    db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    names=[r['table_name'] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='flowsync_app' AND table_type='BASE TABLE' ORDER BY table_name").fetchall()]
    manifest={'format':'flowsync-backup-v2','schema_version':2,'created_at':datetime.now(timezone.utc).isoformat(),'tables':{},'photos':'Transactionally stored in each record payload, same snapshot.'}
    with pyzipper.AESZipFile(target,'w',compression=pyzipper.ZIP_DEFLATED,encryption=pyzipper.WZ_AES) as archive:
        archive.setpassword(key)
        for table in names:
            count=0;digest=hashlib.sha256()
            with db.cursor(name='backup_'+uuid4().hex) as cursor:
                cursor.itersize=1
                cursor.execute(sql.SQL('SELECT * FROM flowsync_app.{}').format(sql.Identifier(table)))
                with archive.open('tables/'+table+'.jsonl','w',force_zip64=True) as output:
                    for row in cursor:
                        line=(json.dumps(row,ensure_ascii=False,default=default_json)+'\n').encode()
                        output.write(line);digest.update(line);count+=1
            manifest['tables'][table]={'count':count,'sha256':digest.hexdigest()}
        if push_key_path is not None:
            try:
                with open(push_key_path,'rb') as source:private=source.read(65537)
            except FileNotFoundError:
                manifest['push_key']={'status':'absent'}
            else:
                validate_push_key_bytes(private)
                archive.writestr('secrets/push-vapid.pem',private)
                manifest['push_key']={'status':'included','sha256':hashlib.sha256(private).hexdigest()}
        archive.writestr('manifest.json',json.dumps(manifest))
    return manifest

def validate_push_key_bytes(private):
    if len(private)>65536:raise ValueError('Invalid push key in backup')
    from cryptography.hazmat.primitives import serialization
    from cryptography.exceptions import UnsupportedAlgorithm
    from notifications import public_vapid_key
    try:public_vapid_key(serialization.load_pem_private_key(private,password=None))
    except (ValueError,TypeError,UnsupportedAlgorithm):raise ValueError('Invalid push key in backup') from None


def verify_stream_snapshot(source,key):
    with pyzipper.AESZipFile(source) as archive:
        archive.setpassword(key);manifest=json.loads(archive.read('manifest.json'))
        if manifest.get('format')!='flowsync-backup-v2':raise ValueError('Unknown streaming backup format')
        for table,expected in manifest['tables'].items():
            if not table.replace('_','').isalnum():raise ValueError('Invalid table name')
            digest=hashlib.sha256();count=0
            with archive.open('tables/'+table+'.jsonl') as stream:
                for line in stream:
                    json.loads(line);digest.update(line);count+=1
            if count!=expected['count'] or digest.hexdigest()!=expected['sha256']:raise ValueError('Backup manifest mismatch')
        push=manifest.get('push_key')
        if push is not None:
            if not isinstance(push,dict) or push.get('status') not in ('absent','included'):raise ValueError('Invalid push key manifest')
            if push['status']=='included':
                info=archive.getinfo('secrets/push-vapid.pem')
                if info.file_size>65536:raise ValueError('Invalid push key in backup')
                private=archive.read(info)
                validate_push_key_bytes(private)
                if hashlib.sha256(private).hexdigest()!=push.get('sha256'):raise ValueError('Push key backup mismatch')
    return manifest


def restore_push_key(source,key,target):
    """Restore only to a new explicit path; never replace an existing key."""
    manifest=verify_stream_snapshot(source,key)
    if manifest.get('push_key',{}).get('status')!='included':raise ValueError('Backup has no push key')
    with pyzipper.AESZipFile(source) as archive:
        archive.setpassword(key)
        info=archive.getinfo('secrets/push-vapid.pem')
        if info.file_size>65536:raise ValueError('Invalid push key in backup')
        private=archive.read(info)
    validate_push_key_bytes(private)
    if hashlib.sha256(private).hexdigest()!=manifest['push_key']['sha256']:raise ValueError('Push key backup mismatch')
    descriptor=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(descriptor,'wb') as output:
        output.write(private);output.flush();os.fsync(output.fileno())

def restore_stream_snapshot(db,source,key):
    manifest=verify_stream_snapshot(source,key)
    class Rows:
        def __init__(self,table):self.table=table
        def __iter__(self):
            with pyzipper.AESZipFile(source) as archive:
                archive.setpassword(key)
                with archive.open('tables/'+self.table+'.jsonl') as stream:
                    for line in stream:yield json.loads(line)
    restore_snapshot(db,{'tables':{table:Rows(table) for table in manifest['tables']}})
    return manifest

def configured_key():
    settings=storage_settings();encoded=settings['backup_key_b64']
    try:
        key=base64.b64decode(encoded,validate=True)
        export_encoded=settings['export_key_b64']
        export_key=base64.b64decode(export_encoded,validate=True) if export_encoded else None
        if len(key)<32 or key==export_key:raise ValueError()
        return key
    except ValueError:raise HTTPException(503,'Separate backup key and offline recovery copy are required') from None

def _perform_backup():
    settings=storage_settings();target=settings['backup_dir']
    if not target:raise HTTPException(503,'Off-machine backup directory is not configured')
    key=configured_key()
    try:
        configured_count=settings['backup_keep_count']
        keep=int(configured_count) if configured_count else None
        if keep is not None and keep<=0:raise ValueError()
    except ValueError:raise HTTPException(503,'Backup retention count must be a positive integer') from None
    # Before mkdir: a disconnected share must not become a folder on the HAOS disk.
    if settings['network_storage_required'] and not on_network_storage(target):
        raise HTTPException(503,'Backup directory is not on connected network storage')
    directory=Path(target);directory.mkdir(parents=True,exist_ok=True)
    filename='flowsync-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+str(uuid4())+'.zip'
    temporary=directory/(filename+'.partial')
    try:
        with os.fdopen(os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as out:
            from notifications import push_settings
            with database() as db:write_stream_snapshot(db,out,key,push_key_path=push_settings()['private_key_file'])
            out.flush();os.fsync(out.fileno())
        # Verify bytes read back from the destination, before promoting or pruning.
        verify_stream_snapshot(temporary,key)
        temporary.replace(directory/filename)
        status={'last_success_at':datetime.now(timezone.utc).isoformat(),'filename':filename,'restore_verified':False,'offline_key_recovery_verified':False,'retention_cleanup':'pending' if keep else 'not_requested'}
        status_tmp=directory/'status.partial';status_tmp.write_text(json.dumps(status));status_tmp.replace(directory/'status.json')
        # No removal without an explicit retention count, and only after this set succeeded.
        if keep:
            try:
                for old in sorted(directory.glob('flowsync-*.zip'),key=lambda p:p.stat().st_mtime,reverse=True)[keep:]:old.unlink()
                status['retention_cleanup']='completed'
            except OSError:status['retention_cleanup']='warning'
            try:
                status_tmp.write_text(json.dumps(status));status_tmp.replace(directory/'status.json')
            except OSError:status['retention_cleanup']='warning'
        return status
    except OSError:raise HTTPException(507,'Backup destination unavailable; previous sets retained') from None
    finally:
        try:temporary.unlink(missing_ok=True)
        except OSError:
            import logging
            logging.getLogger('uvicorn.error').warning('Encrypted partial backup cleanup unavailable; inspect backup destination')

def perform_backup():
    from backup_health import report_health
    try:status=_perform_backup()
    except Exception:
        report_health('failed',attempt=True)
        raise
    report_health('backup_written',attempt=True,retention_cleanup=status.get('retention_cleanup'))
    if status.get('retention_cleanup')=='warning':report_health('retention_warning')
    return status

def file_backup_status():
    settings=storage_settings();target=settings['backup_dir']
    if not target:return {'configured':False,'status':'not_configured','rpo_verified':False,'rto_verified':False}
    try:
        if settings['network_storage_required'] and not on_network_storage(target):raise OSError('Backup storage disconnected')
        status=json.loads((Path(target)/'status.json').read_text())
        filename=status['filename']
        if not isinstance(filename,str) or Path(filename).name!=filename or not filename.startswith('flowsync-') or not filename.endswith('.zip'):
            raise ValueError('Invalid backup filename')
        archive=Path(target)/filename
        if archive.is_symlink() or not archive.is_file():raise ValueError('Backup file unavailable')
        completed=datetime.fromisoformat(status['last_success_at'])
        if completed.tzinfo is None:raise ValueError('Timezone missing')
        age=(datetime.now(timezone.utc)-completed).total_seconds()
        if age<0:raise ValueError('Future backup timestamp')
    except (OSError,ValueError,TypeError,KeyError,AttributeError):return {'configured':True,'status':'unknown','rpo_verified':False,'rto_verified':False}
    return {**status,'configured':True,'status':'stale' if age>3600 else 'backup_written','age_seconds':age,'rpo_verified':False,'rto_verified':False}

@router.get('/backup-status')
def backup_status(admin:Admin):
    result=file_backup_status()
    with database() as db:health=db.execute("SELECT value FROM flowsync_app.settings WHERE key='_backup_health'").fetchone()
    if health:
        value=health['value']
        result.update({k:value[k] for k in ('last_attempt_at','last_attempt_status','retention_cleanup') if k in value})
        if value.get('last_attempt_status')=='failed':result['status']='failed'
    return result

class BackupAction(BaseModel):reauth_token:str
@router.post('/backups/run')
def backup_now(body:BackupAction,admin:Admin):
    with database() as db:require_reauth(db,admin,body.reauth_token)
    return perform_backup()

async def backup_loop():
    """Opt-in scheduler. Disabled until deployment explicitly provides an interval."""
    import asyncio,logging
    interval=storage_settings()['backup_interval_seconds']
    if not interval:return
    try:
        seconds=int(interval)
        if seconds<=0:raise ValueError()
    except ValueError:
        logging.getLogger('uvicorn.error').warning('Backup schedule configuration invalid');return
    while True:
        try:await asyncio.to_thread(perform_backup)
        except Exception as e:logging.getLogger('uvicorn.error').warning('Scheduled backup failed (%s); previous sets retained',type(e).__name__)
        await asyncio.sleep(seconds)
