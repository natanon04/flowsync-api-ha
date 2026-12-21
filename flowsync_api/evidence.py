"""Explicit evidence review and deletion. No automatic deletion worker."""
from datetime import datetime,timezone
from uuid import UUID
from typing import Literal
from pydantic import BaseModel,Field,StrictBool
from fastapi import APIRouter,HTTPException
from psycopg.types.json import Jsonb
from accounts import Admin,database
from business import require_reauth,audit
from policies import timestamp
router=APIRouter(prefix='/api/v1',tags=['Evidence administration'])

def sanitized(value):
    import hashlib,base64
    if isinstance(value,list):return [sanitized(v) for v in value]
    if isinstance(value,dict):
        result={k:sanitized(v) for k,v in value.items() if k!='bytes'}
        if 'bytes' in value:
            try:result['content_sha256']=hashlib.sha256(base64.b64decode(value['bytes'])).hexdigest()
            except (ValueError,TypeError):result['content_sha256']='unreadable'
        return result
    return value

def photo_policy(row,policy,linked_disputed=False):
    p=row['payload'];kind=row['kind']
    important=kind in {'batch','filter_change','repair'} or (kind=='work' and p.get('workflow') in {'drain','media_replace','pp_replace'})
    override=p.get('photo_group') or policy.get('type_groups',{}).get(p.get('workflow',kind))
    if override in ('important','general'):important=override=='important'
    years=policy.get('important_years' if important else 'general_years',5 if important else 1)
    try:
        years=int(years)
        if years<=0:raise ValueError()
        created=row['actual_at'];year=created.year+years
        try:due_at=created.replace(year=year)
        except ValueError:due_at=created.replace(year=year,day=28)
        due=datetime.now(timezone.utc)>=due_at
    except (ValueError,TypeError,OverflowError):due=False;due_at=None
    held=p.get('disputed') is True or bool(linked_disputed)
    return {'group':'important' if important else 'general','due_at':due_at,'due':due,'held':held}

@router.get('/photo-review')
def review(admin:Admin):
    with database() as db:
        setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='retention'").fetchone()
        policy=setting['value'] if setting else {}
        disputed={str(row['id']) for row in db.execute("SELECT id FROM flowsync_app.records WHERE payload->>'disputed'='true'").fetchall()}
        rows=db.execute("SELECT id,kind,actual_at,payload-'photos' AS payload,jsonb_array_length(coalesce(payload->'photos','[]'::jsonb)) AS photo_count FROM flowsync_app.records WHERE jsonb_array_length(coalesce(payload->'photos','[]'::jsonb))>0 ORDER BY actual_at").fetchall()
    return {'records':[{'id':r['id'],'kind':r['kind'],'actual_at':r['actual_at'],'photo_count':r['photo_count'],**photo_policy(r,policy,linked_disputed=r['payload'].get('conflict_archive') and bool(set(r['payload'].get('links',[]))&disputed))} for r in rows]}

class EvidenceAction(BaseModel):
    reauth_token:str
    reason:str=Field(min_length=1,max_length=2000)
    group:Literal['important','general']|None=None
    disputed:StrictBool|None=None

@router.post('/evidence/{record_id}/review')
def evidence_action(record_id:UUID,body:EvidenceAction,admin:Admin):
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        row=db.execute('SELECT * FROM flowsync_app.records WHERE id=%s FOR UPDATE',(record_id,)).fetchone()
        if not row:raise HTTPException(404,'Record not found')
        before=dict(row['payload']);p=dict(before)
        if body.group is not None:p['photo_group']=body.group
        if body.disputed is not None:p['disputed']=body.disputed
        result=db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s RETURNING id,payload,version',(Jsonb(p),record_id)).fetchone()
        audit(db,admin,record_id,'evidence_review',sanitized(before),sanitized(p),body.reason)
    return result

@router.post('/evidence/{record_id}/exception')
def evidence_exception(record_id:UUID,body:EvidenceAction,admin:Admin):
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        row=db.execute('SELECT payload FROM flowsync_app.records WHERE id=%s FOR UPDATE',(record_id,)).fetchone()
        if not row:raise HTTPException(404,'Record not found')
        p={**row['payload'],'evidence_exception':{'approved_by':admin['id'],'approved_at':datetime.now(timezone.utc).isoformat(),'reason':body.reason}}
        db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(p),record_id))
        audit(db,admin,record_id,'evidence_exception',None,sanitized(p),body.reason)
    return {'id':record_id,'evidence_missing':True,'exception':p['evidence_exception']}

class DeletePhotos(BaseModel):
    record_ids:list[UUID]=Field(min_length=1,max_length=100)
    confirm:StrictBool
    reason:str=Field(min_length=1,max_length=2000)
    reauth_token:str

@router.post('/photo-deletions')
def delete_photos(body:DeletePhotos,admin:Admin):
    if body.confirm is not True:raise HTTPException(422,'Explicit confirmation required')
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        setting=db.execute("SELECT value FROM flowsync_app.settings WHERE key='retention'").fetchone();policy=setting['value'] if setting else {}
        from business import RECORD_COLUMNS
        rows=db.execute('SELECT '+RECORD_COLUMNS+' FROM flowsync_app.records r WHERE r.id=ANY(%s) ORDER BY r.id FOR UPDATE OF r',(body.record_ids,)).fetchall()
        if len(rows)!=len(set(body.record_ids)):raise HTTPException(404,'Some records not found')
        for r in rows:
            linked=[]
            if r['payload'].get('conflict_archive') and r['payload'].get('links'):linked=db.execute("SELECT payload->'disputed' AS disputed FROM flowsync_app.records WHERE id=ANY(%s) FOR SHARE",([UUID(value) for value in r['payload']['links']],)).fetchall()
            status=photo_policy(r,policy,linked_disputed=any(row['disputed'] is True for row in linked))
            if status['held']:raise HTTPException(409,'Photo is held for dispute/investigation')
            if not status['due']:raise HTTPException(409,'Photo retention period has not elapsed')
        for r in rows:
            original_photos=db.execute("SELECT payload->'photos' AS photos FROM flowsync_app.records WHERE id=%s",(r['id'],)).fetchone()['photos'] or []
            before={**r['payload'],'photos':original_photos}
            p={**r['payload'],'photos':[],'photos_deleted_at':datetime.now(timezone.utc).isoformat(),'photos_deleted_by':admin['id']}
            db.execute('UPDATE flowsync_app.records SET payload=%s,version=version+1,updated_at=now() WHERE id=%s',(Jsonb(p),r['id']))
            # Historical values retain metadata/checksums, not a hidden surviving image copy.
            for event in db.execute('SELECT id,before_value,after_value FROM flowsync_app.audit WHERE record_id=%s',(r['id'],)).fetchall():
                db.execute('UPDATE flowsync_app.audit SET before_value=%s,after_value=%s WHERE id=%s',(Jsonb(sanitized(event['before_value'])),Jsonb(sanitized(event['after_value'])),event['id']))
            audit(db,admin,r['id'],'photos_deleted',sanitized(before),sanitized(p),body.reason)
    return {'deleted_from_records':[r['id'] for r in rows],'retained_history':True,'note':'Existing encrypted backup copies follow their separate retention policy.'}
